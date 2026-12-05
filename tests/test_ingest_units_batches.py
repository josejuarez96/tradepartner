"""One EDGAR batch: build outside the lock, write under it (DP5, #4065; spec #4035 req 5-7, 12).

Equality (a) and no-look-ahead (b) run the real `EdgarFilingSource` over the #2629
100-night scenario (`tests/lookahead/test_incremental_edgar.py`'s simulated SEC) on its
last night, with the `master.chains` edit in force: the full store is today's
`--rebuild-index`; the batched store is the same index with every derived table emptied,
then built by `ingest_units.run_batches` three CIKs at a time. The scenario carries a chain
pair (107 -> 108, which also reuse the ticker GEE), a co-registrant FSN accession (109,
110) and the benchmark SPY; this module's source adds a reused `filing` pair (112 lists
102's BET) that no stored row couples, so only `coupling.pair_holders` widening joins it,
plus statement and event records so those writers run. A naive three-CIK range
would cut the co-registrant pair.

The kill tests drive the DP3 synthetic store (`tests/bench/synthetic_store.py`) in a
subprocess and SIGKILL it inside a batch's transaction and between batches. Every
store lives under pytest's temp root.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import duckdb
import pytest
from lookahead.test_incremental_edgar import (
    _load,
    _NoPrices,
    _settings,
    _SimSource,
    _store_under_tmp,  # noqa: F401 (module-scoped autouse guard: stores stay under tmp)
    _with,
    _with_chain,
)
from store.test_work_units import WIDE_CIKS, wide_store

from tradepartner import diskfloor
from tradepartner import ingest_units as units
from tradepartner.adapters.filings import CoverListing, CoverPage, FilingEvent, StatementFactRecord
from tradepartner.config import Settings
from tradepartner.ingest import ingest_session
from tradepartner.store import coupling, work_units
from tradepartner.store.asof import (
    facts_as_of,
    filing_events_as_of,
    listings_as_of,
    statement_facts_as_of,
)
from tradepartner.store.build_fingerprint import stage_rules_digests
from tradepartner.store.db import open_for_write, open_read_only
from tradepartner.store.master import securities_as_of
from tradepartner.store.retraction import underived_as_of
from tradepartner.store.work_units import PER_CIK_STAGES, RETRY_DIGEST
from tradepartner.universe import universe_as_of

SCENARIO = Path(__file__).resolve().parent / "fixtures/edgar/incremental/scenario.json"
BENCH = Path(__file__).resolve().parent / "bench"

#: Every table a batch writes (its derived rows, the ledger and the underived checks).
DERIVED = (
    "securities",
    "listings",
    "delistings",
    "classifications",
    "facts",
    "statement_facts",
    "filing_events",
    "successor_chains",
    "snapshot_sightings",
    "master_underived",
    "underived_checks",
    "work_units",
)
#: Compared row for row (spec test (a)): the run's own columns left out.
COMPARED = (*DERIVED[:-3], "master_underived")
RUN_COLUMNS = frozenset({"ingested_at", "run_id", "recorded_at", "checked_at", "committed_at"})
#: The reused `filing` pair this module adds: 112's cover lists 102's (BET, NASDAQ).
REUSER, HOLDER = "0000000112", "0000000102"


class _UnitsSource(_SimSource):
    """The scenario's source, with statement and event records for its cover filings
    and 8-Ks, and 112's cover listing 102's ticker (a pair no stored row couples)."""

    def cover_pages(self, cik: str) -> list[CoverPage]:
        pages = super().cover_pages(cik)
        if cik != REUSER:
            return pages
        listing = (CoverListing("Common Stock", "BET", "NASDAQ"),)
        return [CoverPage(p.cik, p.accession, p.accepted_at, listing) for p in pages]

    def statement_facts(self, cik: str) -> list[StatementFactRecord]:
        out = []
        for filing, record in self._records(cik):
            if filing.form not in ("10-K", "10-Q") or record.accepted_at is None:
                continue
            end = filing.filed_on - timedelta(days=30)
            start = end - timedelta(days=90)
            for name, tag, value in (
                ("revenue", "Revenues", 1000.0 + int(cik[-3:])),
                ("cost_of_revenue", "CostOfRevenue", 400.0),
            ):
                out.append(
                    StatementFactRecord(
                        cik,
                        name,
                        tag,
                        start,
                        end,
                        value,
                        "USD",
                        filing.form,
                        filing.accession,
                        record.accepted_at,
                        filing.filed_on,
                        False,
                    )
                )
        return out

    def filing_events(self, cik: str) -> list[FilingEvent]:
        return [
            FilingEvent(cik, filing.accession, filing.form, "2.02", record.accepted_at)
            for filing, record in self._records(cik)
            if filing.form == "8-K" and record.accepted_at is not None
        ]


class _Clock:
    """A clock later than the night's, one millisecond per read, that a test can move."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        self.now += timedelta(milliseconds=1)
        return self.now


def _batch_settings(settings: Settings, **maintenance: Any) -> Settings:
    budget = settings.maintenance.model_copy(update={"batch_ciks": 3, **maintenance})
    return settings.model_copy(update={"maintenance": budget})


def _copy(settings: Settings, src: Path, dst: Path) -> Settings:
    shutil.copytree(src, dst)
    store = settings.store.model_copy(update={"path": str(dst / "store.duckdb")})
    edgar = settings.edgar.model_copy(update={"cache_dir": str(dst / "edgar-cache")})
    return settings.model_copy(update={"store": store, "edgar": edgar})


def _empty_derived(settings: Settings) -> None:
    """The index stays; every derived row and the `edgar` run rows go."""
    with open_for_write(settings) as conn:
        for table in DERIVED:
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM ingestion_runs WHERE source IN ('edgar', 'edgar_units')")


def _all_ciks(settings: Settings) -> list[str]:
    with open_read_only(settings) as conn:
        found = conn.execute("SELECT DISTINCT cik FROM filing_index ORDER BY 1").fetchall()
    return [cik for (cik,) in found]


def _components(settings: Settings, at: datetime) -> list[frozenset[str]]:
    with open_read_only(settings) as conn:
        return coupling.components(conn, _all_ciks(settings), settings, at=at)


def _rows(settings: Settings, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
    with open_read_only(settings) as conn:
        return conn.execute(sql, list(params)).fetchall()


def _table(settings: Settings, table: str, run_from: datetime) -> list[tuple[Any, ...]]:
    """`table`'s rows without the run's columns; a `known_at` at or after the run's
    clock (a `_refiled` re-insert, a snapshot row) reads as the run itself."""
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        conn.execute("SET TimeZone='UTC'")
        columns = [
            c
            for (c,) in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = ? "
                "ORDER BY ordinal_position",
                [table],
            ).fetchall()
            if c not in RUN_COLUMNS
        ]
        rows = conn.execute(f"SELECT {', '.join(columns)} FROM {table}").fetchall()
    known = columns.index("known_at") if "known_at" in columns else None
    out = []
    for row in rows:
        values = list(row)
        if known is not None and values[known] is not None and values[known] >= run_from:
            values[known] = "RUN"
        out.append(tuple(values))
    return sorted(out, key=repr)


@dataclass
class _Stores:
    full: Settings
    batched: Settings
    partial: Settings
    night: datetime
    components: list[frozenset[str]]
    outcomes: list[units.BatchOutcome] = field(default_factory=list)
    partial_outcomes: list[units.BatchOutcome] = field(default_factory=list)
    end: datetime | None = None


@pytest.fixture(scope="module")
def stores(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Stores]:
    scenario = _load(json.loads(SCENARIO.read_text()))
    sec = scenario.sec
    root = tmp_path_factory.mktemp("units")
    sec.now = datetime.combine(scenario.nights[-1], datetime.min.time()).replace(
        hour=23, minute=30, tzinfo=UTC
    )
    base = _settings(root, "full", scenario.first_year)
    base = _with(_with_chain(base, scenario.chain_entry), filing_events_enabled=True)
    full = _batch_settings(base)
    source = _UnitsSource(full, sec)
    try:
        result = ingest_session(
            full,
            prices=_NoPrices(),
            filings=source,
            source="edgar",
            clock=lambda: sec.now,
            rebuild_index=True,
        )
    finally:
        source.close()
    assert result.ok, [(r.source, r.status, r.message) for r in result.runs]
    batched = _copy(full, root / "full", root / "batched")
    partial = _copy(full, root / "full", root / "partial")
    for settings in (batched, partial):
        _empty_derived(settings)
    components = _components(batched, sec.now)
    clock = _Clock(sec.now)
    out = _Stores(full, batched, partial, sec.now, components)
    for settings, target, chosen in (
        (batched, out.outcomes, components),
        (partial, out.partial_outcomes, components[: len(components) // 2]),
    ):
        source = _UnitsSource(settings, sec)
        try:
            target.extend(units.run_batches(settings, source, chosen, clock))
        finally:
            source.close()
    out.end = clock.now
    yield out


def test_components_keep_the_coupled_pairs_together_where_a_cik_range_would_cut(
    stores: _Stores,
) -> None:
    by_cik = {cik: component for component in stores.components for cik in component}
    assert by_cik["0000000107"] == by_cik["0000000108"]  # the master.chains pair
    assert by_cik["0000000109"] == by_cik["0000000110"]  # the co-registrant FSN accession
    ciks = _all_ciks(stores.batched)
    size = stores.batched.maintenance.batch_ciks
    naive = [frozenset(ciks[i : i + size]) for i in range(0, len(ciks), size)]
    assert not any({"0000000109", "0000000110"} <= b for b in naive)  # a range cuts it
    # 112 and 102 share no stored row on an empty store: nothing couples them yet.
    assert by_cik[REUSER] != by_cik[HOLDER]


def test_every_batch_commits_and_the_reused_pair_widens_its_batch(stores: _Stores) -> None:
    assert stores.outcomes and all(o.status == "ok" for o in stores.outcomes)
    reuser = next(o for o in stores.outcomes if REUSER in o.ciks)
    assert HOLDER in reuser.ciks  # pair_holders found 102's stored BET row
    assert "widened: " in reuser.message and "widened: 0" not in reuser.message


def test_the_batched_store_equals_the_full_build_row_for_row(stores: _Stores) -> None:
    """Spec test (a): every derived table equal, the run's own clock columns aside."""
    for table in COMPARED:
        full = _table(stores.full, table, stores.night)
        batched = _table(stores.batched, table, stores.night)
        assert batched == full, table
    assert _table(stores.full, "facts", stores.night)  # the comparison is not vacuous
    assert _table(stores.full, "statement_facts", stores.night)
    assert _table(stores.full, "filing_events", stores.night)
    assert _table(stores.full, "successor_chains", stores.night)


def _frame(frame: Any) -> list[tuple[Any, ...]]:
    keep = [c for c in frame.columns if c not in RUN_COLUMNS]
    return sorted(frame.select(keep).rows(), key=repr)


def _reads(settings: Settings, t: datetime) -> dict[str, list[tuple[Any, ...]]]:
    with open_read_only(settings) as conn:
        out = {
            "securities": _frame(securities_as_of(conn, t)),
            "listings": _frame(listings_as_of(conn, t)),
            "facts": _frame(facts_as_of(conn, t)),
            "statement_facts": _frame(statement_facts_as_of(conn, t)),
            "filing_events": _frame(filing_events_as_of(conn, t)),
            "underived": _frame(underived_as_of(conn, t)),
        }
        universe = universe_as_of(conn, t, settings)
        out["universe"] = _frame(universe.members)
    return out


def _acceptance(rows: list[tuple[Any, ...]], run_from: datetime) -> list[tuple[Any, ...]]:
    """`rows` with a run-clock instant (at or after the run's start) read as the run."""
    return sorted(
        (
            tuple("RUN" if isinstance(v, datetime) and v >= run_from else v for v in row)
            for row in rows
        ),
        key=repr,
    )


def test_every_as_of_read_is_equal_at_a_grid_of_t(stores: _Stores) -> None:
    """Spec test (a): `securities_as_of`, `listings_as_of`, `facts_as_of`, the statement
    and event reads, `universe_as_of` and `underived_as_of`, equal at past and later t."""
    assert stores.end is not None
    grid = [
        stores.night - timedelta(days=60),
        stores.night - timedelta(days=1),
        stores.end + timedelta(seconds=1),
        stores.end + timedelta(days=30),
    ]
    for t in grid:
        full, batched = _reads(stores.full, t), _reads(stores.batched, t)
        for name, rows in full.items():
            assert _acceptance(batched[name], stores.night) == _acceptance(rows, stores.night), (
                name,
                t,
            )
        assert full["facts"] or t < stores.night - timedelta(days=30)


def test_pending_ciks_read_as_a_subset_of_the_full_build_never_later(stores: _Stores) -> None:
    """Spec test (b): with half the components pending, `facts_as_of` and
    `universe_as_of` return a subset of the full build's answer, no row known after t."""
    assert stores.end is not None
    assert stores.partial_outcomes and all(o.status == "ok" for o in stores.partial_outcomes)
    for t in (stores.night - timedelta(days=10), stores.end + timedelta(seconds=1)):
        with open_read_only(stores.partial) as conn:
            facts = facts_as_of(conn, t)
            members = universe_as_of(conn, t, stores.partial).members
        assert all(k <= t for k in facts["known_at"].to_list())
        with open_read_only(stores.full) as conn:
            full_facts = facts_as_of(conn, t)
            full_members = universe_as_of(conn, t, stores.full).members
        keep = [
            c
            for c in full_facts.columns
            if c in facts.columns and c not in RUN_COLUMNS | {"known_at"}
        ]
        assert set(facts.select(keep).rows()) <= set(full_facts.select(keep).rows())
        assert set(members["security_id"].to_list()) <= set(full_members["security_id"].to_list())


def test_the_ledger_has_one_row_per_cik_and_stage_and_checks_only_judged_ciks(
    stores: _Stores,
) -> None:
    ciks = set(_all_ciks(stores.batched))
    rows = _rows(stores.batched, "SELECT stage, unit_key, status, run_id FROM work_units")
    assert {(s, k) for s, k, _, _ in rows} == {(s, c) for s in PER_CIK_STAGES for c in ciks}
    assert {status for _, _, status, _ in rows} == {"done"}
    runs = {
        r
        for (r,) in _rows(
            stores.batched,
            "SELECT run_id FROM ingestion_runs WHERE source = 'edgar_units' AND status = 'ok'",
        )
    }
    assert {run for _, _, _, run in rows} <= runs
    checked = {c for (c,) in _rows(stores.batched, "SELECT cik FROM underived_checks")}
    assert checked == ciks  # nothing failed or was fenced on this night


def test_measured_holds_stay_inside_the_budgets(stores: _Stores) -> None:
    for outcome in stores.outcomes:
        assert outcome.lock_seconds < stores.batched.maintenance.batch_max_lock_seconds
        assert max(outcome.read_holds) < 5.0
        assert 0 < outcome.peak_rss_bytes < 4 * 1024**3
        assert (
            "lock_seconds: "
            in _rows(
                stores.batched,
                "SELECT message FROM ingestion_runs WHERE run_id = ?",
                [outcome.run_id],
            )[0][0]
        )


def test_a_rerun_with_no_input_change_redoes_only_retry_and_unconfirmed_units(
    stores: _Stores, tmp_path: Path
) -> None:
    """P1: with no input change only `RETRY_DIGEST` units (the `master.chains` pair) are
    redone, after the one rebuild a batch's own first snapshot sighting asks for
    (#2295: a sighting waits for its confirming build, as the nightly's touched rule)."""
    assert stores.end is not None
    scenario = _load(json.loads(SCENARIO.read_text()))
    scenario.sec.now = stores.night
    settings = _copy(stores.batched, Path(stores.batched.store.path).parent, tmp_path / "again")
    clock = _Clock(stores.end)
    runs = []
    for _ in range(2):
        source = _UnitsSource(settings, scenario.sec)
        try:
            runs.append(units.run_batches(settings, source, stores.components, clock))
        finally:
            source.close()
    retry = {
        k
        for (k,) in _rows(
            settings,
            "SELECT DISTINCT unit_key FROM work_units WHERE input_digest = ?",
            [RETRY_DIGEST],
        )
    }
    assert retry == {"0000000107", "0000000108"}
    assert all(o.status == "ok" for run in runs for o in run)
    assert [o.ciks for o in runs[1]] == [frozenset(retry)]
    assert len(runs[0]) < len(stores.outcomes)
    # #4093: no rules change, so every redone unit keeps the additive path.
    assert all("statement_rebuilt_ciks: 0" in o.message for run in runs for o in run)
    assert _table(settings, "statement_facts", stores.night) == _table(
        stores.batched, "statement_facts", stores.night
    )


# --- a statements rules change rebuilds the CIK's statement facts (#4093) ------------

#: The tag a rules change adds; the source reads it from cache for old accessions.
NEW_FACT = "buybacks_total"


class _TaggedSource(_UnitsSource):
    """`_UnitsSource` whose cache also answers `NEW_FACT` for every old 10-K/10-Q, as
    the adapter does once the tag is in `edgar.statement_tags` (#3797)."""

    def statement_facts(self, cik: str) -> list[StatementFactRecord]:
        out = super().statement_facts(cik)
        extra = [
            replace(
                record,
                fact_name=NEW_FACT,
                xbrl_tag="PaymentsForRepurchaseOfCommonStock",
                value=7.0,
            )
            for record in out
            if record.fact_name == "revenue"
        ]
        return out + extra


def _tagged(settings: Settings) -> Settings:
    """`settings` with a tag added to `edgar.statement_tags`: the statements rules
    digest moves, as a config change of #3797's kind does."""
    tags = {**settings.edgar.statement_tags, NEW_FACT: ["us-gaap:NewFactForTest"]}
    edgar = settings.edgar.model_copy(update={"statement_tags": tags})
    return settings.model_copy(update={"edgar": edgar})


def _stale_run(stores: _Stores, tmp_path: Path) -> tuple[Settings, list[units.BatchOutcome]]:
    assert stores.end is not None
    scenario = _load(json.loads(SCENARIO.read_text()))
    scenario.sec.now = stores.night
    settings = _tagged(
        _copy(stores.batched, Path(stores.batched.store.path).parent, tmp_path / "tagged")
    )
    assert (
        stage_rules_digests(settings)["statements"]
        != stage_rules_digests(stores.batched)["statements"]
    )
    source = _TaggedSource(settings, scenario.sec)
    try:
        outcomes = units.run_batches(settings, source, stores.components, _Clock(stores.end))
    finally:
        source.close()
    return settings, outcomes


def _new_fact_rows(settings: Settings) -> list[tuple[Any, ...]]:
    return _rows(
        settings,
        "SELECT cik, filing_accession, known_at, ingested_at FROM statement_facts "
        "WHERE fact_name = ? ORDER BY 1, 2, 3",
        [NEW_FACT],
    )


def test_a_rules_change_adds_the_new_tags_rows_for_old_accessions_point_in_time(
    stores: _Stores, tmp_path: Path
) -> None:
    """#4093: the new tag's rows land for accessions already stored, each `known_at`
    its filing's acceptance (no look-ahead: before the run, never at its clock)."""
    assert _new_fact_rows(stores.batched) == []
    settings, outcomes = _stale_run(stores, tmp_path)
    assert outcomes and all(o.status == "ok" for o in outcomes)
    assert any("statement_rebuilt_ciks: 0" not in o.message for o in outcomes)
    rows = _new_fact_rows(settings)
    assert rows
    accepted = dict(
        _rows(
            settings,
            "SELECT DISTINCT filing_accession, known_at FROM statement_facts "
            "WHERE fact_name = 'revenue'",
        )
    )
    for _cik, accession, known_at, ingested_at in rows:
        assert known_at == accepted[accession]  # the filing's own acceptance
        assert known_at < stores.night <= ingested_at
    with open_read_only(settings) as conn:
        first = min(known for _c, _a, known, _i in rows)
        before = statement_facts_as_of(conn, first - timedelta(microseconds=1))
        assert NEW_FACT not in set(before["fact_name"].to_list())
    # every unit is done at the new rules digest, so the next run rebuilds nothing
    digest = stage_rules_digests(settings)["statements"]
    stale = _rows(
        settings,
        "SELECT count(*) FROM work_units WHERE stage = 'statements' AND rules_digest <> ?",
        [digest],
    )
    assert stale == [(0,)]


def test_only_a_done_unit_at_the_current_rules_digest_keeps_the_additive_path() -> None:
    """#4093: no row, another rules digest, or a `failed`/`fenced` row (its digest is
    the new one though its statements may not have been written under it) rebuilds;
    an issuer outside the batch's CIKs never does."""
    at = datetime(2026, 12, 5, tzinfo=UTC)

    def row(cik: str, digest: str, status: str) -> work_units.UnitRow:
        return work_units.UnitRow("statements", cik, "in", digest, status, 0, "r", at)

    previous = {
        "0000000001": row("0000000001", "new", "done"),
        "0000000002": row("0000000002", "old", "done"),
        "0000000004": row("0000000004", "new", "failed"),
        "0000000005": row("0000000005", "new", "fenced"),
    }
    prepared = SimpleNamespace(
        ciks=frozenset(f"000000000{n}" for n in range(1, 6)),
        issuers=tuple(f"000000000{n}" for n in range(1, 7)),  # 6: outside the batch
        previous={"statements": previous},
    )
    assert units._statement_rebuild_ciks(cast(units.PreparedBatch, prepared), "new") == {
        "0000000002",
        "0000000003",
        "0000000004",
        "0000000005",
    }


def test_a_rules_change_batch_equals_the_rebuild_statement_facts_path(
    stores: _Stores, tmp_path: Path
) -> None:
    """#4093: the batch's statement facts equal `--rebuild-statement-facts`' on the
    same store and cache, row for row (the run's own clock columns aside)."""
    assert stores.end is not None
    batched, _outcomes = _stale_run(stores, tmp_path)
    scenario = _load(json.loads(SCENARIO.read_text()))
    scenario.sec.now = stores.night
    full = _tagged(_copy(stores.full, Path(stores.full.store.path).parent, tmp_path / "rebuilt"))
    source = _TaggedSource(full, scenario.sec)
    try:
        result = ingest_session(
            full,
            prices=_NoPrices(),
            filings=source,
            source="edgar",
            clock=_Clock(stores.end),
            rebuild_statement_facts=True,
        )
    finally:
        source.close()
    assert result.ok, [(r.source, r.status, r.message) for r in result.runs]
    rebuilt = _table(full, "statement_facts", stores.night)
    assert any(NEW_FACT in row for row in rebuilt)
    assert _table(batched, "statement_facts", stores.night) == rebuilt


# --- the write's guards ---------------------------------------------------------------


def _fresh(stores: _Stores, tmp_path: Path, name: str) -> tuple[Settings, Any]:
    scenario = _load(json.loads(SCENARIO.read_text()))
    scenario.sec.now = stores.night
    settings = _copy(stores.partial, Path(stores.partial.store.path).parent, tmp_path / name)
    _empty_derived(settings)
    return settings, scenario.sec


def _event(conn: duckdb.DuckDBPyConnection, known_at: datetime, ingested_at: datetime) -> None:
    """Another writer's fact row: a filing event of a CIK outside every batch."""
    conn.execute(
        "INSERT INTO filing_events VALUES ('0000000999', '0000000999-26-000001', '8-K', '', "
        "?, ?, ?, 'edgar', 'filing')",
        [known_at, known_at, ingested_at],
    )


def test_a_moved_writer_version_rebuilds_and_ingested_at_stays_monotonic(
    stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, sec = _fresh(stores, tmp_path, "moved")
    clock = _Clock(stores.night)
    prepare = units.prepare_batch
    nightly: list[datetime] = []

    def with_a_nightly(*args: Any, **kwargs: Any) -> units.PreparedBatch:
        prepared = prepare(*args, **kwargs)
        if not nightly:  # a concurrent nightly commits between prepare and write
            at = clock()
            nightly.append(at)
            with open_for_write(settings) as conn:
                conn.execute(
                    "INSERT INTO ingestion_runs (run_id, started_at, finished_at, status, "
                    "source, mode, rows_added, chunk_cursor, message) "
                    "VALUES ('nightly', ?, ?, 'ok', 'alpaca', 'session', 0, '', '')",
                    [at, at],
                )
                _event(conn, at, at)
        return prepared

    monkeypatch.setattr(units, "prepare_batch", with_a_nightly)
    source = _UnitsSource(settings, sec)
    try:
        outcome = units.run_batch(settings, source, stores.components[0], clock)
    finally:
        source.close()
    assert outcome.status == "ok", outcome.message
    assert outcome.rebuilds == 1
    stamps = _rows(
        settings,
        "SELECT min(ingested_at) FROM securities "
        "UNION ALL SELECT min(committed_at) FROM work_units",
    )
    assert all(stamp > nightly[0] for (stamp,) in stamps)


def test_a_clock_not_later_than_the_store_refuses_and_writes_no_row(
    stores: _Stores, tmp_path: Path
) -> None:
    settings, sec = _fresh(stores, tmp_path, "behind")
    with open_for_write(settings) as conn:
        _event(conn, stores.night, stores.night + timedelta(days=1))
    source = _UnitsSource(settings, sec)
    try:
        outcome = units.run_batch(settings, source, stores.components[0], _Clock(stores.night))
    finally:
        source.close()
    assert outcome.status == "failed"
    assert "back-date" in outcome.message
    assert _rows(settings, "SELECT count(*) FROM work_units") == [(0,)]
    assert _rows(settings, "SELECT count(*) FROM securities") == [(0,)]
    assert _rows(settings, "SELECT status FROM ingestion_runs WHERE source = 'edgar_units'") == [
        ("failed",)
    ]


def test_paused_disk_writes_no_partial_row(
    stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, sec = _fresh(stores, tmp_path, "disk")
    floor = settings.ingest.min_free_disk_gb + settings.maintenance.disk_headroom_gb
    monkeypatch.setattr(diskfloor, "free_bytes", lambda path: int((floor - 0.5) * diskfloor.GB))
    source = _UnitsSource(settings, sec)
    try:
        outcomes = units.run_batches(settings, source, stores.components, _Clock(stores.night))
    finally:
        source.close()
    assert [o.status for o in outcomes] == ["paused_disk"]
    for table in ("work_units", "securities", "facts", "underived_checks"):
        assert _rows(settings, f"SELECT count(*) FROM {table}") == [(0,)], table
    assert _rows(settings, "SELECT count(*) FROM ingestion_runs WHERE source = 'edgar_units'") == [
        (0,)
    ]


def test_an_item_failure_is_a_failed_unit_with_no_underived_check(
    stores: _Stores, tmp_path: Path
) -> None:
    settings, sec = _fresh(stores, tmp_path, "failed")
    target = "0000000101"

    class Failing(_UnitsSource):
        def facts(self, cik: str, names: Sequence[str]) -> Any:
            if cik == target:
                self._fail_item_cik(cik, "503 from the simulated SEC", RuntimeError("503"))
            return super().facts(cik, names)

    component = next(c for c in stores.components if target in c)
    clock = _Clock(stores.night)
    for attempt in (1, 2):
        source = Failing(settings, sec)
        try:
            outcome = units.run_batch(settings, source, component, clock)
        finally:
            source.close()
        assert outcome.status == "ok", outcome.message
        rows = _rows(
            settings,
            "SELECT DISTINCT status, attempts, input_digest FROM work_units WHERE unit_key = ?",
            [target],
        )
        assert rows == [("failed", attempt, RETRY_DIGEST)]
    assert target not in {c for (c,) in _rows(settings, "SELECT cik FROM underived_checks")}
    assert (component - {target}) <= {
        c for (c,) in _rows(settings, "SELECT cik FROM underived_checks")
    }


# --- sizing, the row cap, the FSN edge (pure) -----------------------------------------


def test_batches_are_sized_by_predicted_rows_and_ciks_never_splitting_a_component() -> None:
    a, b, c, d = (frozenset({x}) for x in "abcd")
    pair = frozenset({"e", "f"})
    rows = {"a": 600, "b": 500, "c": 10, "d": 2000, "e": 1, "f": 1}
    batches = units.size_batches([a, b, c, d, pair], rows, max_rows=1000, max_ciks=3)
    assert batches == [(a,), (b, c), (d,), (pair,)]
    assert units.size_batches([a, b, c, pair], {}, max_rows=10**6, max_ciks=3) == [
        (a, b, c),
        (pair,),
    ]
    with pytest.raises(ValueError):
        units.size_batches([a], rows, max_rows=0, max_ciks=1)


def test_a_long_hold_halves_the_row_cap_and_calm_batches_double_it_back() -> None:
    cap = units.RowCap(max_rows=2_000_000, limit_seconds=30.0)
    assert cap.observe(31.0) == 1_000_000
    assert cap.observe(45.0) == 500_000
    for _ in range(units.CALM_BATCHES - 1):
        assert cap.observe(5.0) == 500_000
    assert cap.observe(5.0) == 1_000_000
    assert cap.observe(20.0) == 1_000_000  # neither long nor calm: the streak resets
    for _ in range(units.CALM_BATCHES):
        cap.observe(1.0)
    assert cap.cap == 2_000_000
    for _ in range(40):
        cap.observe(99.0)
    assert cap.cap == 1  # the floor: one component per batch


def test_the_fsn_edge_waits_for_the_filed_months_period() -> None:
    late = datetime(2025, 11, 28, 23, 0, tzinfo=UTC)  # Fri 18:00 ET, filed Mon Dec 1
    rows = [
        ("0000000001", date(2025, 12, 1), late),
        ("0000000002", date(2025, 11, 28), datetime(2025, 11, 28, 15, tzinfo=UTC)),
        ("0000000003", date(2014, 2, 3), datetime(2014, 1, 31, 23, tzinfo=UTC)),
    ]
    nov = units.covered_months((), ["2025_11"])
    assert units.fsn_edge_ciks(rows, nov, first_year=2015) == {"0000000001"}
    dec = units.covered_months((), ["2025_11", "2025_12"])
    assert units.fsn_edge_ciks(rows, dec, first_year=2015) == frozenset()
    assert date(2020, 8, 1) in units.covered_months((), ["2020q3"])


def test_the_budget_caps_refuse_bad_input() -> None:
    conn = duckdb.connect(":memory:")
    work_units.configure_budget(conn, memory_limit="2GB", threads=2, temp_limit="1GB")
    assert conn.execute("SELECT current_setting('threads')").fetchone() == (2,)
    # Any case, as `MaintenanceConfig` accepts it (#4067).
    work_units.configure_budget(conn, memory_limit="2gb", threads=2, temp_limit="1gib")
    for bad in ("2GB'; DROP TABLE x; --", "lots"):
        with pytest.raises(ValueError):
            work_units.configure_budget(conn, memory_limit=bad, threads=2, temp_limit="1GB")
    with pytest.raises(ValueError):
        work_units.configure_budget(conn, memory_limit="2GB", threads=0, temp_limit="1GB")


def test_the_skip_check_of_a_batch_spanning_distant_ciks_fits_the_maintenance_cap(
    tmp_path: Path,
) -> None:
    """#4083: maintain's first batch spans the whole CIK space (priority order). Its
    skip check (`_current`) reads that batch's own index rows on the budgeted
    connection, so it answers under a cap the whole table's aggregate overflows."""
    settings = wide_store(
        tmp_path / "wide.duckdb",
        maintenance={"duckdb_memory_limit": "16MB", "duckdb_threads": 1},
    )
    batch = frozenset({f"{1:010d}", f"{WIDE_CIKS // 2:010d}", f"{WIDE_CIKS:010d}"})
    at = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)
    # No ledger row yet: every unit is pending, so the batch is not skipped.
    assert units._current(settings, object(), batch, lambda: at, [], None) is False  # type: ignore[arg-type]


# --- SIGKILL mid-batch and at a boundary, then a rerun (synthetic store, real adapter) --

_RUNNER = textwrap.dedent(
    """
    import json, os, signal, sys
    from datetime import UTC, datetime
    from pathlib import Path
    sys.path.insert(0, {bench!r})
    import synthetic_store as synth
    from tradepartner import ingest, ingest_units as units
    from tradepartner.store import coupling, work_units
    from tradepartner.store.db import open_read_only

    root = Path(sys.argv[1])
    spec = synth.Spec(ciks=int(sys.argv[2]))
    settings = synth.settings_for(root, spec)
    budget = settings.maintenance.model_copy(update={{"batch_ciks": 8}})
    settings = settings.model_copy(update={{"maintenance": budget}})
    # The synthetic adapter keeps no per-CIK facts cache; its payloads are complete.
    ingest._cache_completeness = lambda source, ciks: ({{}}, {{}})
    mid, after = int(os.environ.get("KILL_MID", 0)), int(os.environ.get("KILL_AFTER", 0))
    record, calls = work_units.record_units, [0]
    def record_or_die(conn, rows):
        calls[0] += 1
        if calls[0] == mid:
            os.kill(os.getpid(), signal.SIGKILL)  # inside the batch's transaction
        return record(conn, rows)
    work_units.record_units = record_or_die
    run, done = units.run_batch, [0]
    def run_or_die(*args, **kwargs):
        outcome = run(*args, **kwargs)
        print(json.dumps({{"status": outcome.status, "ciks": sorted(outcome.ciks),
                           "lock": outcome.lock_seconds, "rss": outcome.peak_rss_bytes,
                           "reads": max(outcome.read_holds, default=0.0)}}), flush=True)
        done[0] += 1
        if done[0] == after:
            os.kill(os.getpid(), signal.SIGKILL)  # between batches
        return outcome
    units.run_batch = run_or_die
    with open_read_only(settings) as conn:
        sql = "SELECT DISTINCT cik FROM filing_index ORDER BY 1"
        ciks = [c for (c,) in conn.execute(sql).fetchall()]
        found = coupling.components(conn, ciks, settings, at=synth.SEED_NIGHT)
    source = synth.make_source(settings, root, lambda: synth.SEED_NIGHT)
    try:
        units.run_batches(settings, source, found, lambda: datetime.now(UTC))
    finally:
        source.close()
    """
)

SYNTH_CIKS = 40


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A seeded synthetic store with every derived row removed: the index only."""
    root = tmp_path_factory.mktemp("synthetic") / "seed"
    script = BENCH / "synthetic_store.py"
    for command in ("generate", "run"):
        subprocess.run(
            [sys.executable, str(script), command, "--root", str(root), "--ciks", str(SYNTH_CIKS)],
            check=True,
            capture_output=True,
            timeout=600,
        )
    sys.path.insert(0, str(BENCH))
    try:
        import synthetic_store as synth
    finally:
        sys.path.remove(str(BENCH))
    _empty_derived(synth.settings_for(root, synth.Spec(ciks=SYNTH_CIKS)))
    return root


def _run(root: Path, runner: Path, **kill: int) -> tuple[int, list[dict[str, Any]]]:
    env = {**os.environ, **{key: str(value) for key, value in kill.items()}}
    done = subprocess.run(
        [sys.executable, str(runner), str(root), str(SYNTH_CIKS)],
        capture_output=True,
        text=True,
        env=env,
        timeout=600,
    )
    lines = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    if done.returncode not in (0, -signal.SIGKILL):
        raise AssertionError(done.stderr[-4000:])
    return done.returncode, lines


def _synthetic_tables(root: Path) -> dict[str, list[tuple[Any, ...]]]:
    sys.path.insert(0, str(BENCH))
    try:
        import synthetic_store as synth
    finally:
        sys.path.remove(str(BENCH))
    settings = synth.settings_for(root, synth.Spec(ciks=SYNTH_CIKS))
    return {t: _table(settings, t, synth.SEED_NIGHT) for t in COMPARED}


@pytest.mark.parametrize("kill", [{"KILL_MID": 3}, {"KILL_AFTER": 2}], ids=["mid", "boundary"])
def test_a_sigkill_then_a_rerun_redoes_at_most_one_batch(
    synthetic: Path, tmp_path: Path, kill: dict[str, int]
) -> None:
    runner = tmp_path / "runner.py"
    runner.write_text(_RUNNER.format(bench=str(BENCH)))
    clean, killed = tmp_path / "clean", tmp_path / "killed"
    shutil.copytree(synthetic, clean)
    shutil.copytree(synthetic, killed)
    code, uninterrupted = _run(clean, runner)
    assert code == 0 and len(uninterrupted) >= 4
    assert all(line["status"] == "ok" for line in uninterrupted)
    assert all(line["lock"] < 30 and line["reads"] < 5 for line in uninterrupted)
    code, before = _run(killed, runner, **kill)
    assert code == -signal.SIGKILL
    committed = {cik for line in before if line["status"] == "ok" for cik in line["ciks"]}
    assert len(before) == 2  # two batches committed, then the kill
    code, after = _run(killed, runner)
    assert code == 0
    redone = {cik for line in after for cik in line["ciks"]}
    assert not redone & committed  # no unit committed before the kill is processed again
    assert len(after) == len(uninterrupted) - len(before)
    assert _synthetic_tables(killed) == _synthetic_tables(clean)
    code, third = _run(killed, runner)
    assert code == 0 and third == []  # current everywhere: nothing to do
