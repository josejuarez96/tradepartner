"""`tradepartner maintain`, `data units` and `--adopt` (DP6, #4069; spec #4035 req 8, 11,
12, 15 and "Migration" 1-3; #4067 items 3-6; #4047 item 4).

The store is the #2629 100-night scenario's last night (`tests/lookahead/
test_incremental_edgar.py`, the real `EdgarFilingSource` over a simulated SEC), seeded by
today's `--rebuild-index`, as DP5's tests build it; each test copies it under its own temp
directory. The yield edges (wall clock, waiters, sleep) are injected, so no test sleeps.
"""

from __future__ import annotations

import functools
import json
import shutil
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import httpx
import pytest
from lookahead.test_incremental_edgar import (
    _load,
    _NoPrices,
    _settings,
    _store_under_tmp,  # noqa: F401 (module-scoped autouse guard: stores stay under tmp)
    _with,
    _with_chain,
)
from test_ingest_units_batches import (
    DERIVED,
    SCENARIO,
    _batch_settings,
    _Clock,
    _empty_derived,
    _table,
    _UnitsSource,
)
from typer.testing import CliRunner

from tradepartner import cli, diskfloor
from tradepartner import ingest as ingest_module
from tradepartner import ingest_maintain as maintain
from tradepartner import ingest_units as units
from tradepartner.adapters.edgar_source import EdgarFilingSource
from tradepartner.config import Settings
from tradepartner.ingest import ingest_session
from tradepartner.store import work_units
from tradepartner.store.build_fingerprint import build_fingerprint
from tradepartner.store.db import open_for_write, open_read_only
from tradepartner.store.work_units import PER_CIK_STAGES, UNKNOWN_DIGEST

EASTERN = ZoneInfo("America/New_York")
#: A Saturday noon: outside every quiet interval (they are weekday intervals).
FREE = datetime(2026, 11, 28, 17, 0, tzinfo=UTC)
#: Tuesday 2026-12-01 16:58:30 ET: inside the default 16:00-21:00 ET quiet interval.
QUIET = datetime(2026, 12, 1, 16, 58, 30, tzinfo=EASTERN)
#: Tuesday 15:59:00 ET: one minute before the 16:00 ET interval opens.
BEFORE_QUIET = datetime(2026, 12, 1, 15, 59, 0, tzinfo=EASTERN)


@dataclass
class _Base:
    settings: Settings
    night: datetime


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Base]:
    """The scenario's last night, seeded by today's `--rebuild-index`."""
    scenario = _load(json.loads(SCENARIO.read_text()))
    sec = scenario.sec
    root = tmp_path_factory.mktemp("maintain")
    sec.now = datetime.combine(scenario.nights[-1], datetime.min.time()).replace(
        hour=23, minute=30, tzinfo=UTC
    )
    settings = _settings(root, "full", scenario.first_year)
    settings = _batch_settings(
        _with(_with_chain(settings, scenario.chain_entry), filing_events_enabled=True)
    )
    source = _UnitsSource(settings, sec)
    try:
        result = ingest_session(
            settings,
            prices=_NoPrices(),
            filings=source,
            source="edgar",
            clock=lambda: sec.now,
            rebuild_index=True,
        )
    finally:
        source.close()
    assert result.ok, [(r.source, r.status, r.message) for r in result.runs]
    yield _Base(settings, sec.now)


def _copy(base: _Base, dst: Path) -> Settings:
    shutil.copytree(Path(base.settings.store.path).parent, dst)
    store = base.settings.store.model_copy(update={"path": str(dst / "store.duckdb")})
    edgar = base.settings.edgar.model_copy(update={"cache_dir": str(dst / "edgar-cache")})
    return base.settings.model_copy(update={"store": store, "edgar": edgar})


def _sec(night: datetime) -> Any:
    scenario = _load(json.loads(SCENARIO.read_text()))
    scenario.sec.now = night
    return scenario.sec


def _rows(settings: Settings, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
    with open_read_only(settings) as conn:
        return conn.execute(sql, list(params)).fetchall()


@pytest.fixture(autouse=True)
def _free_wall(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs that build their own `Edges()` (the CLI, `adopt` without edges) see a free
    wall clock and no waiters, so a test never pauses on the real time of day."""
    free = functools.partial(
        maintain.Edges, now=lambda: FREE, waiters=lambda settings: (), sleep=lambda s: None
    )
    monkeypatch.setattr(maintain, "Edges", free)


class _Edges:
    """Injected yield edges: a fixed wall clock, scripted waiters, recorded sleeps."""

    def __init__(self, now: datetime = FREE, waiters: Sequence[Sequence[int]] = ()) -> None:
        self.wall = now
        self.script = [tuple(w) for w in waiters]
        self.sleeps: list[float] = []
        self.calls = 0
        self.mono = 0.0

    def edges(self) -> maintain.Edges:
        return maintain.Edges(
            now=lambda: self.wall, waiters=self._waiters, sleep=self._sleep, monotonic=self._mono
        )

    def _waiters(self, settings: Settings) -> tuple[int, ...]:
        self.calls += 1
        return self.script.pop(0) if self.script else ()

    def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.mono += seconds

    def _mono(self) -> float:
        self.mono += 0.001
        return self.mono


def _maintain(
    settings: Settings,
    night: datetime,
    clock: _Clock,
    edges: _Edges | None = None,
    **kwargs: Any,
) -> maintain.MaintainResult:
    source = _UnitsSource(settings, _sec(night))
    lines: list[str] = []
    try:
        return maintain.run_maintain(
            settings,
            source,
            clock=clock,
            edges=(edges or _Edges()).edges(),
            echo=lines.append,
            **kwargs,
        )
    finally:
        source.close()


# --- the priority order and the yield predicate (pure) --------------------------------


def test_the_priority_order_is_touched_then_priced_then_the_rest_by_least_cik() -> None:
    found = [frozenset({c}) for c in ("05", "01", "04", "03")] + [frozenset({"02", "09"})]
    ordered = maintain.order_components(found, touched={"04"}, priced={"09", "05"})
    assert ordered == [
        frozenset({"04"}),
        frozenset({"02", "09"}),  # a priced partner lifts its whole component
        frozenset({"05"}),
        frozenset({"01"}),
        frozenset({"03"}),
    ]
    plain = maintain.order_components(found)
    assert len(plain) == len(found) and set(plain) == set(found)  # nothing dropped
    assert [min(c) for c in plain] == ["01", "02", "03", "04", "05"]


def test_a_batch_never_starts_with_a_waiter_or_inside_a_quiet_interval(base: _Base) -> None:
    settings = base.settings
    assert maintain.yield_reason(FREE, settings, (), 120) is None
    assert maintain.yield_reason(FREE, settings, (4242,), 120) == "waiter"
    assert maintain.yield_reason(QUIET, settings, (), 0) == "quiet"


def test_a_batch_cannot_run_past_a_quiet_interval_start(base: _Base) -> None:
    """#4047: `may_start_batch` reads only now; a batch's horizon must be clear too."""
    settings = base.settings
    assert maintain.yield_reason(BEFORE_QUIET, settings, (), 0) is None
    horizon = settings.maintenance.batch_max_seconds  # 120 s, past 16:00 ET
    assert maintain.yield_reason(BEFORE_QUIET, settings, (), horizon) == "quiet"
    assert maintain.yield_reason(BEFORE_QUIET - timedelta(minutes=5), settings, (), horizon) is None


# --- the run --------------------------------------------------------------------------


def test_it_yields_between_batches_when_a_waiter_appears_then_finishes(
    base: _Base, tmp_path: Path
) -> None:
    settings = _copy(base, tmp_path / "s")
    _empty_derived(settings)
    # The first batch's check sees no waiter; the second sees one twice, then none.
    edges = _Edges(waiters=[(), (777,), (777,), ()])
    result = _maintain(settings, base.night, _Clock(base.night), edges, stages=PER_CIK_STAGES)
    assert result.status == "ok", result.message
    assert len(result.batches) >= 2
    assert edges.sleeps == [maintain.WAITER_POLL_SECONDS] * 2
    assert all(o.status == "ok" for o in result.batches)


def test_a_quiet_interval_opening_within_the_horizon_holds_every_batch(
    base: _Base, tmp_path: Path
) -> None:
    """#4047: one minute before 16:00 ET no batch starts (it could run past the start);
    the deadline then stops the run `paused_quiet`, its closing row written while the
    interval is not yet open."""
    settings = _copy(base, tmp_path / "s")
    _empty_derived(settings)
    edges = _Edges(now=BEFORE_QUIET)
    result = _maintain(
        settings, base.night, _Clock(base.night), edges, stages=PER_CIK_STAGES, max_minutes=3
    )
    assert result.status == "paused_quiet" and result.exit_code == 0
    assert result.batches == []
    assert edges.sleeps and set(edges.sleeps) == {maintain.QUIET_POLL_SECONDS}
    assert _rows(settings, "SELECT count(*) FROM work_units") == [(0,)]
    assert _rows(settings, "SELECT status FROM ingestion_runs WHERE source = 'edgar_units'") == [
        ("paused_quiet",)
    ]


def test_a_fresh_adapter_serves_every_renew_interval(
    base: _Base, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3: the adapter's per-CIK memos live as long as it does, so it is replaced."""
    settings = _copy(base, tmp_path / "s")
    _empty_derived(settings)
    monkeypatch.setattr(maintain, "RENEW_SOURCE_BATCHES", 1)
    made: list[_UnitsSource] = []
    closed: list[_UnitsSource] = []

    class Tracked(_UnitsSource):
        def close(self) -> None:
            closed.append(self)
            super().close()

    def renew() -> _UnitsSource:
        made.append(Tracked(settings, _sec(base.night)))
        return made[-1]

    source = _UnitsSource(settings, _sec(base.night))
    try:
        result = maintain.run_maintain(
            settings,
            source,
            clock=_Clock(base.night),
            stages=PER_CIK_STAGES,
            edges=_Edges().edges(),
            echo=lambda line: None,
            renew=renew,
        )
    finally:
        source.close()
    assert result.status == "ok", result.message
    assert len(made) == len(result.batches) >= 2
    assert closed == made  # every adapter the run made is closed by it


def test_inside_a_quiet_interval_nothing_is_written(base: _Base, tmp_path: Path) -> None:
    settings = _copy(base, tmp_path / "s")
    _empty_derived(settings)
    edges = _Edges(now=QUIET)
    result = _maintain(
        settings, base.night, _Clock(base.night), edges, stages=PER_CIK_STAGES, max_minutes=2
    )
    assert result.status == "paused_quiet"
    assert _rows(settings, "SELECT count(*) FROM work_units") == [(0,)]
    # No closing row inside the interval either: a daily job may hold the store.
    assert _rows(settings, "SELECT count(*) FROM ingestion_runs WHERE source = 'edgar_units'") == [
        (0,)
    ]


def test_the_disk_floor_stops_it_paused_disk_with_no_partial_unit(
    base: _Base, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _copy(base, tmp_path / "s")
    _empty_derived(settings)
    floor = settings.ingest.min_free_disk_gb + settings.maintenance.disk_headroom_gb
    monkeypatch.setattr(diskfloor, "free_bytes", lambda path: int((floor - 0.5) * diskfloor.GB))
    result = _maintain(settings, base.night, _Clock(base.night), stages=PER_CIK_STAGES)
    assert result.status == "paused_disk"
    assert result.exit_code == 1
    for table in ("work_units", "securities", "facts", "underived_checks"):
        assert _rows(settings, f"SELECT count(*) FROM {table}") == [(0,)], table
    assert _rows(
        settings, "SELECT status, mode FROM ingestion_runs WHERE source = 'edgar_units'"
    ) == [("paused_disk", "maintain")]


def test_it_refuses_a_store_with_no_committed_index_quarter(tmp_path: Path) -> None:
    """#4067 item 4: snapshot ids are both None on an unseeded store."""
    settings = _settings(tmp_path, "empty", 2026)
    with open_for_write(settings) as conn:
        from tradepartner.store.schema import init_schema

        init_schema(conn)
    clock = _Clock(datetime(2026, 4, 1, tzinfo=UTC))
    result = _maintain(settings, clock.now, clock, stages=PER_CIK_STAGES)
    assert result.status == "refused"
    assert "no committed quarter" in result.message
    assert _rows(settings, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_the_fsn_periods_are_refreshed_before_any_skip_check(
    base: _Base, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4067 item 3: the scan clock and every `_current` check see a period published
    since the last fetch."""
    settings = _copy(base, tmp_path / "s")
    order: list[str] = []
    scan, current = work_units.scan_index, maintain.units._current

    def scan_index(*args: Any, **kwargs: Any) -> Any:
        order.append("scan")
        return scan(*args, **kwargs)

    def is_current(*args: Any, **kwargs: Any) -> bool:
        order.append("current")
        return current(*args, **kwargs)

    class Refreshing(_UnitsSource):
        def _ensure_fsn(self) -> None:
            order.append("fsn")
            super()._ensure_fsn()

    monkeypatch.setattr(work_units, "scan_index", scan_index)
    monkeypatch.setattr(maintain.units, "_current", is_current)
    source = Refreshing(settings, _sec(base.night))
    try:
        maintain.run_maintain(
            settings,
            source,
            clock=_Clock(base.night),
            stages=PER_CIK_STAGES,
            edges=_Edges().edges(),
            echo=lambda line: None,
        )
    finally:
        source.close()
    assert order and order[0] == "fsn"


class _RealFsnSource(_UnitsSource):
    """The scenario's source with the adapter's own `_ensure_fsn` (#4079): the FSN
    page lists the published periods, each `HEAD` is answered, and nothing walks or
    reads the full filing index first; `listings` counts the FSN page requests."""

    _ensure_fsn = EdgarFilingSource._ensure_fsn

    def __init__(self, settings: Settings, sec: Any, listings: list[str]) -> None:
        handle = sec.handle

        def routed(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if request.method == "HEAD" and url.endswith("_notes.zip"):
                return httpx.Response(200, headers={"ETag": '"fsn"'})
            if url.endswith("financial-statement-notes-data-sets"):
                listings.append(url)
            return handle(request)  # type: ignore[no-any-return]

        sec.handle = routed
        super().__init__(settings, sec)

    def filing_index(self, since: datetime | None = None) -> list[Any]:
        raise AssertionError("maintain reads the stored index per CIK, never the full walk")


def test_maintain_refreshes_fsn_on_the_real_adapter_without_a_full_index_read(
    base: _Base, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4079: a non-dry run reaches its batches through the adapter's own `_ensure_fsn`,
    on the first adapter and on every renewed one, with one FSN listing per adapter."""
    settings = _copy(base, tmp_path / "s")
    _empty_derived(settings)
    monkeypatch.setattr(maintain, "RENEW_SOURCE_BATCHES", 1)
    listings: list[str] = []
    made: list[_RealFsnSource] = []

    def renew() -> _RealFsnSource:
        made.append(_RealFsnSource(settings, _sec(base.night), listings))
        return made[-1]

    source = _RealFsnSource(settings, _sec(base.night), listings)
    try:
        result = maintain.run_maintain(
            settings,
            source,
            clock=_Clock(base.night),
            stages=PER_CIK_STAGES,
            edges=_Edges().edges(),
            echo=lambda line: None,
            renew=renew,
        )
    finally:
        source.close()
    assert result.status == "ok", result.message
    assert len(result.batches) >= 2 and len(made) == len(result.batches)
    assert len(listings) == 1 + len(made)  # one FSN listing per adapter, as the nightly
    assert _rows(settings, "SELECT count(*) FROM work_units WHERE status = 'done'") != [(0,)]


def test_the_stored_index_stands_in_only_when_bound_and_seeded(tmp_path: Path) -> None:
    """#4079: `index_from_store` keeps `_ensure_fsn`'s guard: no binding, or a store
    with no committed index quarter, still refuses."""
    settings = _settings(tmp_path, "empty", 2026)
    with open_for_write(settings) as conn:
        from tradepartner.store.schema import init_schema

        init_schema(conn)
    source = EdgarFilingSource(
        settings,
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: pytest.fail(f"no request expected: {request.url}")
            )
        ),
    )
    try:
        with pytest.raises(RuntimeError, match="use_index"):
            source.index_from_store()
        with pytest.raises(RuntimeError, match="filing_index"):
            source._ensure_fsn()
        with open_read_only(settings) as conn:
            source.use_index(conn, touched_ciks=frozenset())
            with pytest.raises(RuntimeError, match="no committed quarter"):
                source.index_from_store()
            with pytest.raises(RuntimeError, match="filing_index"):
                source._ensure_fsn()
    finally:
        source.close()


def test_every_connection_carries_the_maintenance_caps(base: _Base, tmp_path: Path) -> None:
    """#4067 item 6 (req 12): memory, threads and temp spill on every maintain read."""
    settings = _copy(base, tmp_path / "s")
    budget = settings.maintenance.model_copy(update={"duckdb_threads": 3})
    settings = settings.model_copy(update={"maintenance": budget})
    with maintain._reader(settings)() as conn:
        assert conn.execute("SELECT current_setting('threads')").fetchone() == (3,)
        limit = conn.execute("SELECT current_setting('memory_limit')").fetchone()
        assert limit is not None and "GiB" in str(limit[0]) and str(limit[0]).startswith("1.8")


def test_planning_reads_predicted_rows_on_one_connection_whatever_the_queue(
    base: _Base, tmp_path: Path
) -> None:
    """#4075: the predicted rows of a 340k-CIK queue were read in 170 slices, each
    re-reading `facts`, `statement_facts` and `filing_index` whole. One grouped read
    serves the whole queue, and equals the per-CIK counts."""
    settings = _copy(base, tmp_path / "s")
    opened: list[int] = []
    reader = maintain._reader(settings)

    @contextmanager
    def counted() -> Iterator[duckdb.DuckDBPyConnection]:
        opened.append(1)
        with reader() as conn:
            yield conn

    stored = [cik for (cik,) in _rows(settings, "SELECT DISTINCT cik FROM filing_index")]
    queue = stored + [f"{n:010d}" for n in range(9_000_000_000, 9_000_005_000)]
    got = maintain._predicted(counted, queue)
    assert len(opened) == 1
    assert set(got) == set(queue)
    for cik in stored:
        expected = sum(
            int(count)
            for (count,) in _rows(
                settings,
                "SELECT count(*) FROM facts WHERE substr(security_id, 1, 10) = ? "
                "UNION ALL SELECT count(*) FROM statement_facts WHERE cik = ? "
                "UNION ALL SELECT count(*) FROM filing_index WHERE cik = ?",
                (cik, cik, cik),
            )
        )
        assert got[cik] == expected
    assert sum(got.values()) > 0


# --- adoption (Migration 1-3) ---------------------------------------------------------


def _quarters(settings: Settings, night: datetime) -> list[str]:
    return [
        maintain.quarter_key(*q)
        for q in ingest_module._index_quarters(settings.edgar.index_first_year, night)
    ]


def _partial(conn: duckdb.DuckDBPyConnection, quarter: str, fingerprint: str) -> None:
    conn.execute(
        "INSERT INTO ingestion_runs (run_id, started_at, finished_at, status, source, mode, "
        "rows_added, chunk_cursor, message) VALUES (?, now(), now(), 'partial', 'edgar_index', "
        "'rebuild_index', 0, ?, ?)",
        [
            f"p-{quarter}-{uuid.uuid4().hex[:8]}",
            quarter,
            f"rule_fingerprint: {fingerprint}; files_read: 1",
        ],
    )


def _set_ok_fingerprint(conn: duckdb.DuckDBPyConnection, fingerprint: str) -> None:
    conn.execute(
        "UPDATE ingestion_runs SET message = regexp_replace(message, "
        "'rule_fingerprint: [0-9a-f]+', 'rule_fingerprint: ' || ?) "
        "WHERE source = 'edgar_index' AND status = 'ok'",
        [fingerprint],
    )


def _ledger(settings: Settings) -> list[tuple[Any, ...]]:
    return _rows(
        settings,
        "SELECT stage, unit_key, input_digest, rules_digest, status, run_id "
        "FROM work_units ORDER BY ALL",
    )


def test_adoption_of_a_seed_under_todays_hash_and_its_idempotence(
    base: _Base, tmp_path: Path
) -> None:
    settings = _copy(base, tmp_path / "s")
    clock = _Clock(base.night)
    runs_before = _rows(settings, "SELECT count(*) FROM ingestion_runs")
    lines: list[str] = []
    plan = maintain.adopt(settings, clock=clock, dry_run=True, echo=lines.append)
    assert _ledger(settings) == []  # the dry run writes nothing
    assert _rows(settings, "SELECT count(*) FROM ingestion_runs") == runs_before
    quarters = _quarters(settings, clock.now)
    assert plan.counts["index"]["adopt_done"] == len(quarters)
    stored = {c for (c,) in _rows(settings, "SELECT DISTINCT cik FROM securities")}
    listed = {c for (c,) in _rows(settings, "SELECT DISTINCT cik FROM filing_index")}
    for stage in PER_CIK_STAGES:
        assert plan.counts[stage]["adopt_stale"] == len(stored & listed)
        assert plan.counts[stage]["pending"] == len(listed - stored)
    assert any("adopt: index:" in line for line in lines)

    maintain.adopt(settings, clock=clock, echo=lines.append)
    ledger = _ledger(settings)
    index = [r for r in ledger if r[0] == "index"]
    assert sorted(r[1] for r in index) == quarters
    assert all(r[4] == "done" and r[2] != UNKNOWN_DIGEST for r in index)
    derived = [r for r in ledger if r[0] != "index"]
    assert {r[2] for r in derived} == {UNKNOWN_DIGEST}  # stale: rows serve as the old build
    assert {r[1] for r in derived} == stored & listed
    # Only the ledger and one run row were written; no derived table moved.
    assert _rows(settings, "SELECT count(*) FROM ingestion_runs") == [(runs_before[0][0] + 1,)]

    runs = _rows(settings, "SELECT count(*) FROM ingestion_runs")
    again = maintain.adopt(settings, clock=clock, echo=lines.append)
    assert _ledger(settings) == ledger  # a second adoption changes nothing
    assert _rows(settings, "SELECT count(*) FROM ingestion_runs") == runs
    assert sum(c["in_ledger"] for c in again.counts.values()) == len(ledger)


def test_adoption_takes_a_partial_seed_newer_than_the_last_ok_row_under_todays_hash(
    base: _Base, tmp_path: Path
) -> None:
    """The 12-05 shape: the last ok row is under another hash, and a partial seed
    under today's hash is newer: only the quarters the partial rows name are adopted."""
    settings = _copy(base, tmp_path / "s")
    today = build_fingerprint(settings).hash
    quarters = _quarters(settings, base.night)
    named = quarters[len(quarters) // 2 :]
    with open_for_write(settings) as conn:
        _set_ok_fingerprint(conn, "0" * 64)
        for quarter in named:
            _partial(conn, quarter, today)
        _partial(conn, quarters[0], "f" * 64)  # a partial under another hash proves nothing
    plan = maintain.adopt(settings, clock=_Clock(base.night), echo=lambda line: None)
    adopted = sorted(r.unit_key for r in plan.index_rows)
    assert adopted == named
    assert plan.counts["index"]["pending"] == len(quarters) - len(named)
    assert "(0 by the last ok row)" in plan.index_case


@pytest.mark.parametrize(
    "sequence",
    [("ok", "other"), ("ok", "today", "other"), ("ok", "other", "today")],
    ids=["other-after-ok", "other-after-today", "today-after-other"],
)
def test_the_newest_row_naming_a_quarter_decides_its_adoption(
    base: _Base, tmp_path: Path, sequence: tuple[str, ...]
) -> None:
    """A quarter another hash re-read after today's rows is not proven (quant-auditor)."""
    settings = _copy(base, tmp_path / "s")
    today = build_fingerprint(settings).hash
    quarter = _quarters(settings, base.night)[0]
    with open_for_write(settings) as conn:
        for kind in sequence[1:]:
            _partial(conn, quarter, today if kind == "today" else "b" * 64)
    plan = maintain.adopt(settings, clock=_Clock(base.night), echo=lambda line: None)
    adopted = {r.unit_key for r in plan.index_rows}
    assert (quarter in adopted) == (sequence[-1] == "today")
    assert len(adopted) == len(_quarters(settings, base.night)) - (sequence[-1] != "today")


def test_adoption_steps_aside_for_a_waiting_job(base: _Base, tmp_path: Path) -> None:
    settings = _copy(base, tmp_path / "s")
    edges = _Edges(waiters=[(99,), (99,), ()])
    maintain.adopt(settings, clock=_Clock(base.night), echo=lambda line: None, edges=edges.edges())
    assert edges.sleeps == [maintain.WAITER_POLL_SECONDS] * 2
    assert _ledger(settings)


@pytest.mark.parametrize(
    ("status", "digest", "complete"),
    [
        ("done", "d", True),
        ("done", work_units.RETRY_DIGEST, True),
        ("fenced", "d", True),
        ("failed", "d", False),
        ("done", UNKNOWN_DIGEST, False),
        ("done", "older", False),
    ],
    ids=["current", "retry", "fenced", "failed", "unknown", "stale"],
)
def test_which_unit_states_let_the_legacy_row_through(
    base: _Base, tmp_path: Path, status: str, digest: str, complete: bool
) -> None:
    settings = _copy(base, tmp_path / "s")
    clock = _Clock(base.night)
    maintain.adopt(settings, clock=clock, echo=lambda line: None)  # every quarter done
    cik = "0000000101"
    rules = maintain.stage_rules_digests(settings)
    with open_for_write(settings) as conn:
        work_units.record_units(
            conn,
            [
                work_units.UnitRow(stage, cik, digest, rules[stage], status, 0, "r", clock())
                for stage in PER_CIK_STAGES
            ],
        )
    with open_read_only(settings) as conn:
        digests = {stage: {cik: "d"} for stage in PER_CIK_STAGES}
        assert maintain.legacy_complete(settings, conn, digests, clock.now) is complete


def _failed_unit_store(settings: Settings, night: datetime, attempts: int) -> tuple[str, _Clock]:
    """A closed legacy gate (a newer partial seed), every quarter adopted, and one CIK
    whose four units are `failed` after `attempts` tries (#4072)."""
    clock = _Clock(night)
    with open_for_write(settings) as conn:
        _partial(conn, _quarters(settings, night)[-1], build_fingerprint(settings).hash)
    maintain.adopt(settings, clock=clock, echo=lambda line: None)
    cik = "0000000101"
    rules = maintain.stage_rules_digests(settings)
    with open_for_write(settings) as conn:
        work_units.record_units(
            conn,
            [
                work_units.UnitRow(
                    stage, cik, "d", rules[stage], "failed", 0, "r", clock(), attempts, "boom"
                )
                for stage in PER_CIK_STAGES
            ],
        )
    return cik, clock


def _write_legacy(settings: Settings, base: _Base, clock: _Clock, cik: str) -> bool:
    with open_read_only(settings) as conn:
        version = maintain.store_version(conn)
    source = _UnitsSource(settings, _sec(base.night))
    try:
        digests = {stage: {cik: "d"} for stage in PER_CIK_STAGES}
        return maintain.write_legacy_row(settings, source, clock, digests, version)
    finally:
        source.close()


def test_a_unit_failed_past_its_cap_counts_complete_and_rides_filename_incomplete(
    base: _Base, tmp_path: Path
) -> None:
    """#4072: one bad CIK must not keep the flag-off gate closed; it is carried in
    `filename_incomplete` like a `RETRY_DIGEST` CIK and counted."""
    settings = _copy(base, tmp_path / "s")
    cik, clock = _failed_unit_store(settings, base.night, attempts=3)
    with open_read_only(settings) as conn:
        assert not maintain.legacy_gate_open(conn, settings)
        assert maintain.failed_past_cap_ciks(conn) == {cik}
        digests = {stage: {cik: "d"} for stage in PER_CIK_STAGES}
        assert maintain.legacy_complete(settings, conn, digests, clock.now)
    assert _write_legacy(settings, base, clock, cik)
    with open_read_only(settings) as conn:
        assert maintain.legacy_gate_open(conn, settings)
        cursor = conn.execute(
            "SELECT chunk_cursor FROM ingestion_runs WHERE source = 'edgar_index' "
            "AND status = 'ok' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        lines = maintain.census_lines(conn, settings, ("master",), clock.now)
    assert cursor is not None and cik in json.loads(cursor[0])["touch"]["filename_incomplete"]
    assert any("1 failed past cap" in line for line in lines)


def test_a_unit_failed_under_its_cap_still_blocks_the_legacy_row(
    base: _Base, tmp_path: Path
) -> None:
    settings = _copy(base, tmp_path / "s")
    cik, clock = _failed_unit_store(settings, base.night, attempts=1)
    with open_read_only(settings) as conn:
        assert maintain.failed_past_cap_ciks(conn) == set()
        digests = {stage: {cik: "d"} for stage in PER_CIK_STAGES}
        assert not maintain.legacy_complete(settings, conn, digests, clock.now)
    assert not _write_legacy(settings, base, clock, cik)
    with open_read_only(settings) as conn:
        assert not maintain.legacy_gate_open(conn, settings)


def test_a_waiting_job_holds_the_scan_before_its_first_read(
    base: _Base, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """safety-reviewer: the scan's reads step aside too, not only the batches."""
    settings = _copy(base, tmp_path / "s")
    edges = _Edges(now=QUIET)
    opened: list[int] = []
    real = maintain.open_read_only

    def counted(*args: Any, **kwargs: Any) -> Any:
        opened.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(maintain, "open_read_only", counted)
    result = _maintain(
        settings, base.night, _Clock(base.night), edges, stages=PER_CIK_STAGES, max_minutes=2
    )
    assert result.status == "paused_quiet"
    assert opened == []  # no read connection inside the quiet interval


def test_adoption_with_a_mismatched_index_fingerprint_adopts_no_quarter(
    base: _Base, tmp_path: Path
) -> None:
    settings = _copy(base, tmp_path / "s")
    with open_for_write(settings) as conn:
        _set_ok_fingerprint(conn, "a" * 64)
    plan = maintain.adopt(settings, clock=_Clock(base.night), echo=lambda line: None)
    assert plan.index_rows == []
    assert plan.counts["index"]["pending"] == len(_quarters(settings, base.night))
    assert all(r.input_digest == UNKNOWN_DIGEST for r in plan.unit_rows)  # still adopted stale


def test_after_adoption_maintain_processes_exactly_the_listed_units_then_writes_the_legacy_row(
    base: _Base, tmp_path: Path
) -> None:
    """Migration: a following `maintain` processes exactly the units adoption listed
    stale or pending; once every unit is complete it writes the legacy-compatible `ok`
    row (req 15), so the flag-off gate a newer partial seed closed opens again."""
    settings = _copy(base, tmp_path / "s")
    today = build_fingerprint(settings).hash
    quarters = _quarters(settings, base.night)
    with open_for_write(settings) as conn:
        _partial(conn, quarters[-1], today)  # a partial seed newer than the last ok row
        assert not maintain.legacy_gate_open(conn, settings)
        conn.execute(  # forget one quarter's files: the store no longer proves it
            "DELETE FROM edgar_index_files WHERE path LIKE ?",
            [f"%/{quarters[0][:4]}/QTR{quarters[0][-1]}/%"],
        )
    clock = _Clock(base.night)
    plan = maintain.adopt(settings, clock=clock, echo=lambda line: None)
    listed = {
        stage: plan.counts[stage]["adopt_stale"] + plan.counts[stage]["pending"]
        for stage in PER_CIK_STAGES
    }
    assert plan.counts["index"]["pending"] == 1

    result = _maintain(settings, base.night, clock)
    assert result.status == "ok", result.message
    assert result.quarters == 1  # the quarter adoption could not prove, and only it
    assert {stage: result.queued[stage] for stage in PER_CIK_STAGES} == listed
    processed = {cik for outcome in result.batches for cik in outcome.ciks}
    # #4090: the CIK that files no form a builder reads is settled, not batched.
    assert result.settled == 1
    assert len(processed) + result.settled == max(listed.values())

    for _ in range(3):  # first sightings ask one confirming build (#2295)
        if result.legacy_row:
            break
        result = _maintain(settings, base.night, clock)
        assert result.status == "ok", result.message
    assert result.legacy_row
    with open_read_only(settings) as conn:
        assert maintain.legacy_gate_open(conn, settings)
        row = conn.execute(
            "SELECT mode, message FROM ingestion_runs WHERE source = 'edgar_index' "
            "AND status = 'ok' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    assert row is not None and row[0] == "maintain" and f"rule_fingerprint: {today}" in row[1]
    again = _maintain(settings, base.night, clock)
    assert not again.legacy_row  # the gate is open: no second row


def test_no_legacy_row_while_a_unit_is_stale(base: _Base, tmp_path: Path) -> None:
    settings = _copy(base, tmp_path / "s")
    with open_for_write(settings) as conn:
        _partial(conn, _quarters(settings, base.night)[-1], build_fingerprint(settings).hash)
    clock = _Clock(base.night)
    maintain.adopt(settings, clock=clock, echo=lambda line: None)
    result = _maintain(settings, base.night, clock, stages=("index", "master"))
    assert not result.legacy_row  # not every stage was asked for
    with open_read_only(settings) as conn:
        assert not maintain.legacy_gate_open(conn, settings)
        digests = {stage: {"0000000101": "x"} for stage in PER_CIK_STAGES}
        assert not maintain.legacy_complete(settings, conn, digests, clock.now)


@pytest.mark.parametrize("moved", [False, True], ids=["same-store", "store-moved"])
def test_the_legacy_row_is_refused_when_the_store_moved_after_the_scan(
    base: _Base, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    """quant-auditor: digests from before the lock count only if no writer moved the
    index snapshot or writer version between the final scan and the lock."""
    settings = _copy(base, tmp_path / "s")
    with open_for_write(settings) as conn:
        _partial(conn, _quarters(settings, base.night)[-1], build_fingerprint(settings).hash)
    monkeypatch.setattr(maintain, "legacy_complete", lambda *args, **kwargs: True)
    with open_read_only(settings) as conn:
        snapshot, writer = maintain.store_version(conn)
    version = (snapshot, (writer or 0) + 1) if moved else (snapshot, writer)
    source = _UnitsSource(settings, _sec(base.night))
    try:
        written = maintain.write_legacy_row(settings, source, _Clock(base.night), {}, version)
    finally:
        source.close()
    assert written is not moved
    with open_read_only(settings) as conn:
        assert maintain.legacy_gate_open(conn, settings) is not moved


# --- the commands ---------------------------------------------------------------------


def _app(settings: Settings, night: datetime) -> Any:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    return cli.make_app(settings=lambda: settings, clock=lambda: night, edgar_client=client)


def test_adopt_dry_run_and_data_units_on_the_command_line(base: _Base, tmp_path: Path) -> None:
    settings = _copy(base, tmp_path / "s")
    runner = CliRunner()
    app = _app(settings, base.night)
    dry = runner.invoke(app, ["maintain", "--adopt", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "adopt: master:" in dry.output and "nothing written" in dry.output
    assert _ledger(settings) == []
    done = runner.invoke(app, ["maintain", "--adopt"])
    assert done.exit_code == 0, done.output
    census = runner.invoke(app, ["data", "units", "--stage", "master"])
    assert census.exit_code == 0, census.output
    assert "edgar_units master:" in census.output and "(today's rules)" in census.output
    assert "pending (no ledger row)" in census.output
    bad = runner.invoke(app, ["maintain", "--stage", "bogus"])
    assert bad.exit_code == cli.USAGE_ERROR
    mixed = runner.invoke(app, ["maintain", "--adopt", "--stage", "master"])
    assert mixed.exit_code == cli.USAGE_ERROR


@pytest.mark.parametrize(
    ("flags", "stages"),
    [
        (["--rebuild-index"], maintain.STAGES),
        (["--statement-backfill", "--bulk-from-cache"], ("statements",)),
    ],
    ids=["rebuild-index", "statement-backfill"],
)
def test_with_the_flag_on_the_seed_and_the_backfill_route_to_maintain(
    base: _Base,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    stages: tuple[str, ...],
) -> None:
    settings = _with(_copy(base, tmp_path / "s"), units_enabled=True)
    seen: list[tuple[str, ...]] = []

    def fake(s: Settings, source: Any, **kwargs: Any) -> maintain.MaintainResult:
        seen.append(tuple(kwargs["stages"]))
        return maintain.MaintainResult("ok")

    monkeypatch.setattr(maintain, "run_maintain", fake)
    result = CliRunner().invoke(_app(settings, base.night), ["ingest", "--source", "edgar", *flags])
    assert result.exit_code == 0, result.output
    assert seen == [tuple(stages)]


def test_with_the_flag_off_the_seed_is_not_routed(
    base: _Base, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _copy(base, tmp_path / "s")
    assert not settings.edgar.units_enabled
    monkeypatch.setattr(
        maintain, "run_maintain", lambda *a, **k: pytest.fail("routed with the flag off")
    )
    monkeypatch.setattr(cli, "ingest_session", lambda *a, **k: ingest_module.IngestResult(()))
    result = CliRunner().invoke(
        _app(settings, base.night), ["ingest", "--source", "edgar", "--rebuild-index"]
    )
    assert result.exit_code == 0, result.output


# --- settling CIKs no builder reads (#4090) -------------------------------------------

#: The scenario's one filer of no form a per-CIK builder reads (an SC 13D only).
NON_COMPANY = "0000950123"
#: The exchange that files the scenario's 25-NSE under its own CIK: a delisting form,
#: so it is never settled although the build derives nothing for it either.
EXCHANGE = "0000876661"


def _add_index_row(settings: Settings, cik: str, form: str, accession: str) -> None:
    """One more `filing_index` row, copied from the SC 13D row with `cik`, `form` and
    `accession` replaced."""
    with open_for_write(settings) as conn:
        conn.execute(
            "INSERT INTO filing_index SELECT * REPLACE (? AS cik, ? AS form, ? AS accession) "
            "FROM filing_index WHERE cik = ? LIMIT 1",
            [cik, form, accession, NON_COMPANY],
        )


def _candidates(settings: Settings, night: datetime, ciks: Sequence[str]) -> frozenset[str]:
    source = _UnitsSource(settings, _sec(night))
    try:
        connect = maintain._reader(settings)
        return units.settle_candidates(
            settings, source, ciks, connect, list(source.companies_snapshot())
        )
    finally:
        source.close()


def test_the_form_set_comes_from_the_builders_own_lists(base: _Base) -> None:
    forms = units.builder_forms(base.settings)
    assert set(base.settings.master.issuer_forms) <= forms
    assert {"25/A", "25-NSE/A", "15-12G", "8-K12B", "N-CSR"} <= forms  # adapter, master, classify
    assert set(base.settings.edgar.event_forms) <= forms
    assert not {"4", "4/A", "SC 13D", "D", "3"} & forms  # SEC forms and Form D: no per-CIK build


def test_only_ciks_filing_no_builder_form_with_nothing_stored_are_candidates(
    base: _Base, tmp_path: Path
) -> None:
    settings = _copy(base, tmp_path / "s")
    _empty_derived(settings)
    _add_index_row(settings, "0000999001", "4", "0000999001-26-000001")  # a Form 4 filer
    _add_index_row(settings, "0000999002", "10-K/A", "0000999002-26-000001")  # an amendment
    _add_index_row(settings, "0000884394", "4", "0000884394-26-000001")  # a snapshot sighting
    ciks = [c for (c,) in _rows(settings, "SELECT DISTINCT cik FROM filing_index")]
    assert _candidates(settings, base.night, ciks) == {NON_COMPANY, "0000999001"}


def test_maintain_settles_the_non_company_ciks_in_one_write_and_batches_the_rest(
    base: _Base, tmp_path: Path
) -> None:
    settings = _copy(base, tmp_path / "s")
    _empty_derived(settings)
    clock = _Clock(base.night)
    result = _maintain(settings, base.night, clock, stages=PER_CIK_STAGES)
    assert result.status == "ok", result.message
    assert result.settled == 1
    batched = {cik for outcome in result.batches for cik in outcome.ciks}
    assert NON_COMPANY not in batched and EXCHANGE in batched
    rows = _rows(
        settings,
        "SELECT stage, status, rows_written, input_digest FROM work_units WHERE unit_key = ?",
        [NON_COMPANY],
    )
    assert sorted(r[0] for r in rows) == sorted(PER_CIK_STAGES)
    assert all(r[1:3] == ("done", 0) and r[3] != work_units.RETRY_DIGEST for r in rows)
    settle_runs = _rows(
        settings,
        "SELECT count(*) FROM ingestion_runs WHERE source = 'edgar_units' "
        "AND message LIKE 'settled: 1 ciks%'",
    )
    assert settle_runs == [(1,)]
    again = _maintain(settings, base.night, clock, stages=PER_CIK_STAGES)
    assert again.status == "ok" and again.settled == 0  # current: neither settled nor batched
    assert NON_COMPANY not in {c for o in again.batches for c in o.ciks}


def test_settling_writes_exactly_what_the_batched_build_writes(
    base: _Base, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Equality (#4090): with settling off, the batched build writes no derived row
    for the settled CIK, and both stores are equal table for table, ledger included."""
    settled = _copy(base, tmp_path / "settled")
    batched = _copy(base, tmp_path / "batched")
    for settings in (settled, batched):
        _empty_derived(settings)
    result = _maintain(settled, base.night, _Clock(base.night), stages=PER_CIK_STAGES)
    assert result.status == "ok" and result.settled == 1
    with monkeypatch.context() as patch:
        patch.setattr(units, "settle_candidates", lambda *args, **kwargs: frozenset())
        plain = _maintain(batched, base.night, _Clock(base.night), stages=PER_CIK_STAGES)
    assert plain.status == "ok" and plain.settled == 0
    assert NON_COMPANY in {c for o in plain.batches for c in o.ciks}
    for table in DERIVED:
        assert _table(settled, table, base.night) == _table(batched, table, base.night), table
    for table in DERIVED[:-3]:  # the batch wrote no derived row for it
        assert not [r for r in _table(batched, table, base.night) if NON_COMPANY in repr(r)]
    assert _rows(batched, "SELECT count(*) FROM underived_checks WHERE cik = ?", [NON_COMPANY]) == [
        (1,)
    ]


def test_a_settled_cik_is_stale_again_once_it_files_a_form_a_builder_reads(
    base: _Base, tmp_path: Path
) -> None:
    settings = _copy(base, tmp_path / "s")
    _empty_derived(settings)
    clock = _Clock(base.night)
    assert _maintain(settings, base.night, clock, stages=PER_CIK_STAGES).settled == 1
    _add_index_row(settings, NON_COMPANY, "10-K", "0000950123-26-000099")
    assert _candidates(settings, base.night, [NON_COMPANY]) == frozenset()
    source = _UnitsSource(settings, _sec(base.night))
    try:
        found = maintain.scan(
            settings,
            source,
            list(source.companies_snapshot()),
            clock(),
            maintain._reader(settings),
            PER_CIK_STAGES,
        )
    finally:
        source.close()
    assert all(NON_COMPANY in found.stale[stage] for stage in PER_CIK_STAGES)


def test_a_settle_write_after_the_store_moved_writes_nothing(base: _Base, tmp_path: Path) -> None:
    settings = _copy(base, tmp_path / "s")
    _empty_derived(settings)
    with open_read_only(settings) as conn:
        snapshot, writer = maintain.store_version(conn)
    digests = {stage: {NON_COMPANY: "d"} for stage in PER_CIK_STAGES}
    clock = _Clock(base.night)
    later = (snapshot, (writer or 0) + 1)
    moved = units.settle_units(settings, [NON_COMPANY], digests, clock, later)
    assert moved.status == units.MOVED and not moved.ciks
    assert _rows(settings, "SELECT count(*) FROM work_units") == [(0,)]
    done = units.settle_units(settings, [NON_COMPANY], digests, clock, (snapshot, writer))
    assert done.status == "ok" and done.ciks == {NON_COMPANY}
    assert _rows(settings, "SELECT count(*) FROM work_units") == [(len(PER_CIK_STAGES),)]


def test_a_settle_write_that_fails_leaves_the_store_unchanged_and_batches_the_cik(
    base: _Base, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _copy(base, tmp_path / "s")
    _empty_derived(settings)

    def broken(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("disk said no")

    monkeypatch.setattr(work_units, "record_settled", broken)
    result = _maintain(settings, base.night, _Clock(base.night), stages=PER_CIK_STAGES)
    assert result.status == "ok", result.message
    assert result.settled == 0
    assert NON_COMPANY in {c for o in result.batches for c in o.ciks}  # built as before
    failed = _rows(
        settings,
        "SELECT count(*) FROM ingestion_runs WHERE source = 'edgar_units' AND status = 'failed' "
        "AND message LIKE '%disk said no%'",
    )
    assert failed == [(1,)]
