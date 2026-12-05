"""The sweep runner (strategy-lab spec req 2; plan task T107; #1218).

Every case runs `run_sweep` on a temp-file copy of a lab store built once per
module: the fixture universe with the lab tables, H1's fixture twin registered
pre-lab with its family rules and run once (an `ok` trial, so the family is ready
for a sweep), and `tests/fixtures/sweeps/fixture-sweep.md` registered (four
variants: `strategy.top_fraction` x `schedule.rebalance_cadence`, so two read
groups of two, one per cadence). The twin and the sweep share a window that
fits the fixture bars (2017-01-03 to 2020-06-30): holdout 2019-05-01 to
2020-06-30, so the default window ends at close(2019-04-30) at `month_end` and
close(2019-04-26) at `week_end` (cutoffs differ by cadence).

The live `settings.store.path` is the copy (a non-synthetic run, as the CLI's)
unless a case passes `store_path`. The clock is a fake one starting on a
Saturday, when no configured quiet interval applies, unless a case is about
quiet intervals; the checkout reads clean (`code_version` patched), so failures
count toward terminal failure as on a clean checkout.

`template` shrinks every case's inputs (#1776) so each runs in seconds: it prunes
the store to `LAB_UNIVERSE` (the two benchmark series and every security carrying
a `shares_outstanding` fact, the only ones that can pass universe rule 7, so the
sweep plans and trades exactly the members the full fixture would) and copies the
files with `EDITS_SMALL` (in-sample from 2019-02-28, a one-level cost grid).
`long_template` is the same store with the `EDITS_LONG` window (from 2018-10-31),
for the one case whose clamped window must reach back before its 2018-12-31
development boundary. The one end-to-end smoke test (`test_a_full_size_sweep_smoke`)
runs `full_template` -- the whole fixture universe with the `EDITS` window
(in-sample from 2018-01-31) and five cost levels -- at today's size.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conftest import load_universe_fixtures, mark_pre_lab
from pydantic import ValidationError

from tradepartner.backtest import engine, frozen, hypothesis, lab, promotion, sweep, sweep_report
from tradepartner.backtest.holdout import Flags
from tradepartner.backtest.results import family_n
from tradepartner.backtest.run import run_hypothesis
from tradepartner.config import Settings
from tradepartner.store import lab_queries, lab_registry, lab_schema, registry, schema
from tradepartner.store.db import configure_connection, insert_row, open_for_write, utc_now

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SWEEP_SOURCE = FIXTURES / "sweeps" / "fixture-sweep.md"
TWIN_SOURCE = FIXTURES / "hypotheses" / "fixture-momentum.md"
SLUG = "fixture-sweep"


@pytest.mark.parametrize("store_path", ["", "   "])
def test_on_store_refuses_blank_path(tmp_path: Path, store_path: str) -> None:
    live = Settings(_env_file=None, store={"path": str(tmp_path / "live.duckdb")})
    with pytest.raises(ValidationError, match="path must be a file path"):
        lab._on_store(live, store_path)


def test_on_store_accepts_file_path(tmp_path: Path) -> None:
    live = Settings(_env_file=None, store={"path": str(tmp_path / "live.duckdb")})
    path = tmp_path / "fixture.duckdb"
    updated = lab._on_store(live, path)
    assert updated.store.path == str(path)
    assert lab._on_store(live, None) is live


#: The window the full-size smoke test's fixture files are copied with, today's inputs:
#: a ~15-month in-sample window (2018-01-31..2019-04-30) and the four extra per-side
#: cost levels.
EDITS = (
    ("in_sample_start = 2017-01-31", "in_sample_start = 2018-01-31"),
    ("start = 2023-01-03", "start = 2019-05-01"),
    ("end = 2025-12-31", "end = 2020-06-30"),
)
#: The shrunk window every case but the full-size smoke test copies its files with
#: (#1776): the same holdout, a ~2-month in-sample window (2019-02-28..2019-04-30, so
#: the default window still ends on `LAST_SESSION` and still overlaps another family's
#: holdout months, and each group still holds the two rebalance sessions a Sharpe
#: needs), and a one-level cost grid (the base rate at 0 bp, so the base and gross
#: books coincide and the runner marks one book per step instead of five).
EDITS_SMALL = (
    ("in_sample_start = 2017-01-31", "in_sample_start = 2019-02-28"),
    ("start = 2023-01-03", "start = 2019-05-01"),
    ("end = 2025-12-31", "end = 2020-06-30"),
    ("per_side_bps = 15.0", "per_side_bps = 0.0"),
    ("sensitivity_per_side_bps = [0.0, 30.0, 60.0, 100.0]", "sensitivity_per_side_bps = [0.0]"),
)
#: `EDITS_SMALL` with the in-sample window reaching back to 2018-10-31: the one case
#: that writes a development boundary in 2018-12-31 needs a clamped window holding the
#: three `month_end` sessions a Sharpe's two returns need (#1776).
EDITS_LONG = (
    ("in_sample_start = 2017-01-31", "in_sample_start = 2018-10-31"),
    ("start = 2023-01-03", "start = 2019-05-01"),
    ("end = 2025-12-31", "end = 2020-06-30"),
    ("per_side_bps = 15.0", "per_side_bps = 0.0"),
    ("sensitivity_per_side_bps = [0.0, 30.0, 60.0, 100.0]", "sensitivity_per_side_bps = [0.0]"),
)
#: The default window's last rebalance session per cadence (the cutoff's session).
LAST_SESSION = {"month_end": date(2019, 4, 30), "week_end": date(2019, 4, 26)}
#: A session inside the shrunk default window (2019-02-28..2019-04-30): the bar
#: `_insert_bar` ingests mid-run carries it and its close as `known_at`, so it moves the
#: data vintage at every cutoff (#1776).
IN_WINDOW = date(2019, 3, 15)
#: A Saturday: no configured quiet interval (weekdays only) and none within a day.
SATURDAY = datetime(2026, 10, 10, 16, 0, tzinfo=UTC)
#: The registry tables a refused run must leave unchanged.
REGISTRY_TABLES = (
    "trials",
    "trial_results",
    "trial_metrics",
    "trial_equity",
    "trial_rebalances",
    "sweep_runs",
    "sweep_trials",
)
_CLEAN: tuple[str, bool] = ("test-clean", False)
#: The shrunk fixture universe every case but the one full-size smoke test runs on
#: (#1776): the two benchmark series the config names and every fixture security that
#: carries a `shares_outstanding` fact. Universe rule 7 admits a class only from such
#: a fact, so every security this set drops could never be a member, and none is read
#: as a benchmark -- the sweep plans and trades the same members as the full fixture,
#: while the loop scans about three times fewer names and bars from.
LAB_UNIVERSE = frozenset(
    {
        "SEC_DUAL_A",
        "SEC_DUAL_B",
        "SEC_FACTS_RESTATED",
        "SEC_FACTS_STALE",
        "SEC_MTUM",
        "SEC_SPY",
        "SEC_SPLIT_BETWEEN",
        "SEC_SPLIT_FUTURE",
        "SEC_TRANSFER",
        "SEC_WINDOW_DELIST",
    }
)
#: The store tables keyed by `security_id` the shrunk template prunes to `LAB_UNIVERSE`.
_SECURITY_KEYED_TABLES = (
    "securities",
    "listings",
    "classifications",
    "prices_daily",
    "corporate_actions",
    "delistings",
    "facts",
    "symbol_changes",
)


def _prune_universe(conn: duckdb.DuckDBPyConnection) -> None:
    """Delete every row of a `security_id`-keyed table for a security outside
    `LAB_UNIVERSE`, shrinking the store the backtest loop scans (#1776)."""
    ids = sorted(LAB_UNIVERSE)
    for table in _SECURITY_KEYED_TABLES:
        conn.execute(f"DELETE FROM {table} WHERE security_id NOT IN (SELECT UNNEST(?))", [ids])


class FakeClock:
    """A clock that moves only when told to or when the runner sleeps. `on_sleep`
    runs before each sleep advances it."""

    def __init__(self, start: datetime = SATURDAY) -> None:
        self.t = start
        self.sleeps: list[float] = []
        self.on_sleep: Callable[[float], None] | None = None

    def now(self) -> datetime:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self.on_sleep is not None:
            self.on_sleep(seconds)
        self.t += timedelta(seconds=seconds)

    def advance(self, **delta: float) -> None:
        self.t += timedelta(**delta)


def _copy_file(directory: Path, source: Path, edits: tuple[tuple[str, str], ...]) -> Path:
    text = source.read_text()
    for old, new in edits:
        assert old in text, old
        text = text.replace(old, new, 1)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / source.name
    path.write_text(text)
    return path


@contextmanager
def _env(path: Path, tmp: Path) -> Iterator[pytest.MonkeyPatch]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TRADEPARTNER_ENV_FILE", str(tmp / "none.env"))
        mp.setenv("STORE__PATH", str(path))
        yield mp


def _lab_template(
    tmp_path_factory: pytest.TempPathFactory, *, prune: bool, edits: tuple[tuple[str, str], ...]
) -> Path:
    """The lab store a case copies (module docstring). `prune` prunes the fixture
    universe to `LAB_UNIVERSE` and `edits` sets the window and cost grid the copies are
    written with (#1776)."""
    directory = tmp_path_factory.mktemp("lab-template")
    path = directory / "lab.duckdb"
    conn = duckdb.connect(str(path))
    try:
        configure_connection(conn)
        schema.init_schema(conn)
        load_universe_fixtures(conn, FIXTURES / "universe")
        if prune:
            _prune_universe(conn)
    finally:
        conn.close()
    settings = Settings(_env_file=None)
    with _env(path, directory):
        with open_for_write(Settings()) as conn:
            # Registered before the lab tables exist, as H1 was: a lab store refuses
            # a plain standalone file (T104c).
            twin = hypothesis.register(
                conn,
                _copy_file(directory / "files", TWIN_SOURCE, edits),
                registered_by="test",
                settings=settings,
            )
            lab_schema.apply_lab_schema(conn)
            mark_pre_lab(conn, twin.hypothesis_id)
            values = frozen.frozen_values(twin)
            lab_registry.write_fingerprint(
                conn,
                twin.hypothesis_id,
                frozen.fingerprint(twin.family, values, twin.in_sample_start),
            )
            lab_registry.write_family_rules(
                conn,
                family=twin.family,
                first_hypothesis_id=twin.hypothesis_id,
                parent_family=None,
                holdout_start=twin.holdout_start,
                holdout_end=twin.holdout_end,
                in_sample_start=twin.in_sample_start,
                fixed_params=sweep.family_rule_params(values),
                sr_star_seed_annual=None,
                settings=settings,
            )
        assert run_hypothesis(twin.slug, None, None, Flags(), run_by="test").status == "ok"
        with open_for_write(Settings()) as conn:
            sweep.register(
                conn,
                _copy_file(directory / "files", SWEEP_SOURCE, edits),
                settings,
                registered_by="test",
            )
    return path


def _fresh_store(template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh copy of `template`, the live store, read as a clean checkout."""
    path = tmp_path / "lab.duckdb"
    shutil.copy(template, path)
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("STORE__PATH", str(path))
    monkeypatch.setattr(registry, "code_version", lambda repo_dir=None: _CLEAN)
    monkeypatch.setattr(lab_registry, "code_version", lambda repo_dir=None: _CLEAN)
    return path


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The shrunk lab store most cases copy (module docstring, #1776)."""
    return _lab_template(tmp_path_factory, prune=True, edits=EDITS_SMALL)


@pytest.fixture(scope="module")
def long_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The shrunk lab store for the one case whose window must reach back before
    2018-12-31 (the development-boundary case, #1776)."""
    return _lab_template(tmp_path_factory, prune=True, edits=EDITS_LONG)


@pytest.fixture(scope="module")
def full_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The full fixture-universe lab store (#1776): the input of the one end-to-end
    smoke test kept at today's full size."""
    return _lab_template(tmp_path_factory, prune=False, edits=EDITS)


@pytest.fixture
def store(template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh copy of the shrunk template, the live store, read as a clean checkout."""
    return _fresh_store(template, tmp_path, monkeypatch)


@pytest.fixture
def long_store(long_template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh copy of the longer-window shrunk template, read as a clean checkout."""
    return _fresh_store(long_template, tmp_path, monkeypatch)


@pytest.fixture
def full_store(full_template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh copy of the full-universe template, read as a clean checkout (#1776)."""
    return _fresh_store(full_template, tmp_path, monkeypatch)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@contextmanager
def _read(path: Path) -> Iterator[duckdb.DuckDBPyConnection]:
    conn = duckdb.connect(str(path), read_only=True)
    try:
        yield conn
    finally:
        conn.close()


def _sweep_id(path: Path) -> int:
    with _read(path) as conn:
        record = lab_registry.sweep_by_slug(conn, SLUG)
        assert record is not None
        return record.sweep_id


def _variants(path: Path) -> list[tuple[int, int, str, float]]:
    """(variant index, hypothesis id, cadence, top_fraction) in canonical order."""
    with _read(path) as conn:
        rows = []
        for variant in lab_registry.sweep_variants(conn, _sweep_id(path)):
            values = frozen.frozen_values(
                registry.get_hypothesis_by_id(conn, variant.hypothesis_id)
            )
            rows.append(
                (
                    variant.variant_index,
                    variant.hypothesis_id,
                    values["schedule.rebalance_cadence"],
                    values["strategy.top_fraction"],
                )
            )
        return rows


def _counts(path: Path) -> dict[str, int]:
    with _read(path) as conn:
        return {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])  # type: ignore[index]
            for table in REGISTRY_TABLES
        }


def _n(path: Path) -> int:
    with _read(path) as conn:
        return family_n(conn, "momentum")


def _state(path: Path) -> lab_queries.SweepState:
    with _read(path) as conn:
        return lab_queries.sweep_state(conn, _sweep_id(path))


def _insert_bar(path: Path, session: date, known_at: datetime) -> None:
    """One bar for `session`, known at `known_at`, ingested now, of a security no
    variant reads: it moves the data vintage at every cutoff at or after
    `known_at` and nothing else."""
    with open_for_write(Settings(_env_file=None, store={"path": str(path)})) as conn:
        insert_row(
            conn,
            "prices_daily",
            {
                "security_id": "SEC_LAB_TEST",
                "session": session,
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
                "volume": 1,
                "known_at": known_at,
                "ingested_at": utc_now(),
                "source": "alpaca",
                "provenance": "bar",
            },
        )


def _close(session: date) -> datetime:
    return datetime(session.year, session.month, session.day, 20, 0, tzinfo=UTC)


def _by_group(outcome: lab.SweepRunOutcome) -> dict[int, list[int]]:
    groups: dict[int, list[int]] = {}
    for trial in outcome.trials:
        groups.setdefault(trial.read_group_index, []).append(trial.variant_index)
    return groups


# --- sweep run and accounting ---------------------------------------------------


def test_a_retired_sweep_is_refused_before_any_row(store: Path, clock: FakeClock) -> None:
    assert lab.run_sweep(SLUG, clock=clock).n_ok == 4
    with open_for_write(Settings()) as conn:
        decision_id = promotion.retire(conn, SLUG, "the idea is dead")
    before = _counts(store)

    with pytest.raises(
        lab_registry.LabRegistryError,
        match=rf"sweep {SLUG} is retired \(owner_decisions {decision_id}\); "
        "a retired sweep is not run",
    ):
        lab.run_sweep(SLUG, clock=clock)

    assert _counts(store) == before


def test_a_retired_sweep_still_runs_on_a_marked_fixture_copy(
    store: Path, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert lab.run_sweep(SLUG, clock=clock).n_ok == 4
    with open_for_write(Settings()) as conn:
        promotion.retire(conn, SLUG, "the idea is dead")
    before = _counts(store)

    with pytest.raises(lab_registry.LabRegistryError, match="is retired"):
        lab.run_sweep(SLUG, clock=clock)
    assert _counts(store) == before

    monkeypatch.setenv("STORE__PATH", str(tmp_path / "real_store.duckdb"))
    outcome = lab.run_sweep(SLUG, store_path=store, clock=clock)
    assert outcome.synthetic and outcome.n_ok == 4 and outcome.completed


def test_sweep_group_reuses_registry_snapshot_and_close_scan(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ("data_vintage", "store_max_ingested_at", "code_version", "code_tree_sha256")
    calls = {name: 0 for name in names}
    originals = {name: getattr(registry, name) for name in calls}

    def counted(name: str) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            calls[name] += 1
            return originals[name](*args, **kwargs)

        return call

    for name in calls:
        monkeypatch.setattr(registry, name, counted(name))
    outcome = lab.run_sweep(SLUG, clock=clock)
    assert outcome.n_ok == 4
    assert len(_by_group(outcome)) == 2
    assert calls == {
        "data_vintage": 4,  # one open and one close read per group
        "store_max_ingested_at": 2,
        "code_version": 2,
        "code_tree_sha256": 3,  # run preflight plus one per group
    }

    with _read(store) as conn:
        rows = conn.execute(
            "SELECT s.read_group_index, t.data_cutoff, t.data_vintage, "
            "t.store_max_ingested_at, t.code_version, t.code_dirty, t.code_tree_sha256 "
            "FROM sweep_trials s JOIN trials t USING (trial_id) "
            "WHERE s.sweep_run_id = ? ORDER BY s.read_group_index, t.trial_id",
            [outcome.sweep_run_id],
        ).fetchall()
        assert len(rows) == 4
        for group_rows in (rows[:2], rows[2:]):
            assert group_rows[0] == group_rows[1]
            _, cutoff, vintage, maximum, version, dirty, tree = group_rows[0]
            assert vintage == originals["data_vintage"](conn, cutoff)
            assert maximum == originals["store_max_ingested_at"](conn)
            assert (version, dirty) == originals["code_version"]()
            assert tree == originals["code_tree_sha256"]()


def test_sweep_group_write_failure_retries_each_trial(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_write = lab.write_results
    calls = 0

    def fail_once(*args: Any, **kwargs: Any) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            real_write(*args, **kwargs)
            raise RuntimeError("temporary write failure")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(lab, "write_results", fail_once)
    outcome = lab.run_sweep(SLUG, clock=clock)
    assert outcome.n_ok == 4 and outcome.completed
    with _read(store) as conn:
        row = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT trial_id) FROM sweep_trials WHERE sweep_run_id = ?",
            [outcome.sweep_run_id],
        ).fetchone()
        assert row == (4, 4)


def test_sweep_group_detects_vintage_appearing_after_empty_open(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_vintage = registry.data_vintage
    calls = 0

    def empty_first_open(*args: Any, **kwargs: Any) -> datetime | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return real_vintage(*args, **kwargs)

    monkeypatch.setattr(registry, "data_vintage", empty_first_open)
    outcome = lab.run_sweep(SLUG, clock=clock)
    first_group = next(iter(_by_group(outcome).values()))
    statuses = {trial.variant_index: trial for trial in outcome.trials}
    assert {statuses[index].message for index in first_group} == {registry.STORE_CHANGED_MESSAGE}


def test_a_plain_run_runs_every_variant_then_nothing_then_rerun_runs_all(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LAB__REGISTRY_SIZE_WARN_GB", "0.000001")
    events: list[tuple[str, int]] = []
    real_open = registry.open_trial

    def recording_open(*args: Any, **kwargs: Any) -> registry.TrialHandle:
        handle = real_open(*args, **kwargs)
        events.append(("open", handle.trial_id))
        return handle

    real_run_many = engine.run_many

    def recording_run_many(variants: Any, *args: Any, **kwargs: Any) -> Any:
        events.append(("run", len(variants)))
        return real_run_many(variants, *args, **kwargs)

    monkeypatch.setattr(registry, "open_trial", recording_open)
    monkeypatch.setattr(engine, "run_many", recording_run_many)
    variants = _variants(store)
    n_before = _n(store)

    first = lab.run_sweep(SLUG, clock=clock)

    assert (first.n_declared, first.n_planned, first.n_ok, first.n_failed) == (4, 4, 4, 0)
    assert first.completed and not first.stopped_by_budget and not first.synthetic
    assert first.warnings and "registry_size_warn_gb" in first.warnings[0]
    # Read groups by cadence, ordered by their lowest canonical index, canonical within.
    cadence = {index: c for index, _, c, _ in variants}
    groups = _by_group(first)
    assert [sorted(members) for members in groups.values()] == list(groups.values())
    assert all(len({cadence[i] for i in members}) == 1 for members in groups.values())
    assert [min(members) for members in groups.values()] == sorted(
        min(members) for members in groups.values()
    )
    # Every variant's handle is opened before its group's first provider call.
    assert [kind for kind, _ in events] == ["open", "open", "run", "open", "open", "run"]
    assert _n(store) == n_before + 4
    with _read(store) as conn:
        trials = conn.execute(
            "SELECT t.trial_id, t.synthetic, t.kind, t.data_vintage, t.code_tree_sha256, "
            "t.data_cutoff, r.status FROM trials t JOIN trial_results r USING (trial_id) "
            "WHERE t.trial_id IN (SELECT trial_id FROM sweep_trials)"
        ).fetchall()
        assert len(trials) == 4
        assert all(not t[1] and t[2] == "in_sample" and t[6] == "ok" for t in trials)
        assert all(t[3] is not None and t[4] is not None for t in trials)
        run = conn.execute(
            "SELECT n_declared, n_planned, n_ok, n_failed, n_terminal_failed, seconds, "
            "n_trials_at_end, sr_star_annual_at_end, completed, finished_at "
            "FROM sweep_runs WHERE sweep_run_id = ?",
            [first.sweep_run_id],
        ).fetchone()
        assert run is not None
        assert run[:5] == (4, 4, 4, 0, 0)
        assert run[5] is not None and run[6] == n_before + 4 and run[7] is not None
        assert run[8] is True and run[9] is not None
        sweep_trials = conn.execute(
            "SELECT COUNT(*), MIN(seconds) FROM sweep_trials WHERE sweep_run_id = ?",
            [first.sweep_run_id],
        ).fetchone()
        assert sweep_trials is not None and sweep_trials[0] == 4 and sweep_trials[1] is not None
        sharpes = registry.family_sharpes(conn, "momentum")
        assert len(sharpes.excess_spy) == 5  # the twin's pair and the four variants'

    second = lab.run_sweep(SLUG, clock=clock)
    assert (second.n_planned, second.n_ok, second.trials) == (0, 0, ())
    assert second.completed
    assert _n(store) == n_before + 4

    third = lab.run_sweep(SLUG, rerun=True, clock=clock)
    assert (third.n_planned, third.n_ok) == (4, 4)
    assert third.completed
    # An identical rerun (same pairs, data vintage and code tree) is not a new return
    # series, so it adds nothing to N (#3127, strategy-lab spec amendment 2026-11-06).
    assert _n(store) == n_before + 4
    with _read(store) as conn:
        assert len(registry.family_sharpes(conn, "momentum").excess_spy) == 5


def test_a_full_size_sweep_smoke(full_store: Path, clock: FakeClock) -> None:
    """The one end-to-end sweep smoke test kept at today's full size (#1776): the whole
    fixture universe over the full `EDITS` window (in-sample from 2018-01-31) and five
    cost levels, so the numbers the shrink moves -- fewer names, a shorter window, one
    extra cost level -- are still exercised end to end. Every other case runs on the
    shrunk `store`."""
    outcome = lab.run_sweep(SLUG, clock=clock)
    assert (outcome.n_declared, outcome.n_planned, outcome.n_ok, outcome.n_failed) == (4, 4, 4, 0)
    assert outcome.completed and not outcome.stopped_by_budget and not outcome.synthetic
    with _read(full_store) as conn:
        trials = conn.execute(
            "SELECT r.status FROM trials t JOIN trial_results r USING (trial_id) "
            "WHERE t.trial_id IN (SELECT trial_id FROM sweep_trials)"
        ).fetchall()
        assert len(trials) == 4 and all(status == ("ok",) for status in trials)
        assert len(registry.family_sharpes(conn, "momentum").excess_spy) == 5
    assert lab.run_sweep(SLUG, clock=clock).n_planned == 0


def test_a_variants_trials_row_records_the_sweep_detail_level(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1197: each variant is opened at `lab.sweep_detail_level`, so its `trials`
    row says `summary` when its stored rows are the summary ones."""
    monkeypatch.setenv("LAB__SWEEP_DETAIL_LEVEL", "summary")
    outcome = lab.run_sweep(SLUG, clock=clock)
    ids = [t.trial_id for t in outcome.trials]
    with _read(store) as conn:
        levels = conn.execute(
            "SELECT DISTINCT detail_level FROM trials WHERE trial_id IN (SELECT UNNEST(?))",
            [ids],
        ).fetchall()
        weights = conn.execute(
            "SELECT COUNT(*) FROM trial_weights WHERE trial_id IN (SELECT UNNEST(?))", [ids]
        ).fetchone()
    assert outcome.n_ok == 4
    assert levels == [("summary",)] and weights == (0,)


def test_a_full_detail_sweep_keeps_and_writes_its_weight_rows(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1448: only a `full` sweep keeps the engine's weight rows, and it writes them."""
    monkeypatch.setenv("LAB__SWEEP_DETAIL_LEVEL", "full")
    real_run_many = engine.run_many
    seen: list[engine.RunManyResults] = []

    def recording(*args: Any, **kwargs: Any) -> engine.RunManyResults:
        out = real_run_many(*args, **kwargs)
        seen.append(out)
        return out

    monkeypatch.setattr(engine, "run_many", recording)
    outcome = lab.run_sweep(SLUG, clock=clock)
    ids = [t.trial_id for t in outcome.trials]
    with _read(store) as conn:
        weights = conn.execute(
            "SELECT COUNT(*) FROM trial_weights WHERE trial_id IN (SELECT UNNEST(?))", [ids]
        ).fetchone()
    assert outcome.n_ok == 4 and weights is not None and weights[0] > 0
    assert all(r.weights for out in seen for lv in out.values() for r in lv.values())


def test_a_store_path_run_is_synthetic_leaves_n_unchanged_and_completes(
    store: Path, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STORE__PATH", str(tmp_path / "real_store.duckdb"))
    n_before = _n(store)
    outcome = lab.run_sweep(SLUG, store_path=store, clock=clock)
    assert outcome.synthetic and outcome.n_ok == 4 and outcome.completed
    with _read(store) as conn:
        flags = conn.execute(
            "SELECT DISTINCT synthetic FROM trials "
            "WHERE trial_id IN (SELECT trial_id FROM sweep_trials)"
        ).fetchall()
    assert flags == [(True,)]
    assert _n(store) == n_before
    # #1218: the synthetic trials count for the store_path run's own planning.
    again = lab.run_sweep(SLUG, store_path=store, clock=clock)
    assert again.n_planned == 0 and again.completed


def test_an_unmarked_store_path_is_refused_before_any_trial(
    store: Path, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A lab store with no `store_markers` fixture row: built without the fixture
    # loader (the only writer of the row), as a copy of the real store would be.
    unmarked = tmp_path / "unmarked.duckdb"
    conn = duckdb.connect(str(unmarked))
    try:
        configure_connection(conn)
        schema.init_schema(conn)
        lab_schema.apply_lab_schema(conn)
    finally:
        conn.close()
    monkeypatch.setenv("STORE__PATH", str(tmp_path / "real_store.duckdb"))
    before = _counts(unmarked)
    with pytest.raises(registry.UnmarkedStoreRefused):
        lab.run_sweep(SLUG, store_path=unmarked, clock=clock)
    assert _counts(unmarked) == before


def test_a_plain_fixture_store_raises_lab_not_initialised(
    fixture_store_path: Path, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("STORE__PATH", str(fixture_store_path))
    with pytest.raises(lab_schema.LabNotInitialised):
        lab.run_sweep(SLUG, clock=clock)


def test_the_size_guard_refuses_with_every_table_unchanged(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LAB__REGISTRY_SIZE_REFUSE_GB", "0.000001")
    before = _counts(store)
    with pytest.raises(lab.RegistryTooLarge):
        lab.run_sweep(SLUG, clock=clock)
    assert _counts(store) == before


def test_a_window_reading_another_familys_exam_is_refused_before_any_row(
    long_store: Path, clock: FakeClock
) -> None:
    """#1441: a registration that reads another family's holdout months (one made
    before the guard, or before that family's rules) refuses to run without the
    development boundary row, writing nothing; with the row the window ends before
    those months and the sweep runs."""
    with open_for_write(Settings()) as conn:
        twin = registry.get_hypothesis(conn, "fixture-momentum")
        lab_registry.write_family_rules(
            conn,
            family="profitability",
            first_hypothesis_id=twin.hypothesis_id,
            parent_family=None,
            holdout_start=date(2019, 1, 2),
            holdout_end=date(2019, 3, 29),
            in_sample_start=date(2018, 1, 31),
            fixed_params={},
            sr_star_seed_annual=None,
            settings=Settings(_env_file=None),
        )
    before = _counts(long_store)
    with pytest.raises(
        sweep.DefaultWindowOverlapError, match=r"'profitability''s \[2019-01-02, 2019-03-29\]"
    ):
        lab.run_sweep(SLUG, clock=clock)
    assert _counts(long_store) == before

    with open_for_write(Settings()) as conn:
        registry.write_development_boundary(conn, boundary=date(2018, 12, 31), reason="test")
    outcome = lab.run_sweep(SLUG, clock=clock)
    assert outcome.n_ok == outcome.n_planned == 4


# --- failure isolation and terminal failure ----------------------------------------


def test_a_variant_failure_is_isolated_and_becomes_terminal_then_rerun_counts_fresh(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    index, _, cadence, top = next(v for v in _variants(store) if v[0] == 3)
    real_plan = engine._plan

    def failing_plan(view: Any, settings: Settings, *args: Any, **kwargs: Any) -> Any:
        if settings.schedule.rebalance_cadence == cadence and settings.strategy.top_fraction == top:
            raise RuntimeError("injected variant error")
        return real_plan(view, settings, *args, **kwargs)

    monkeypatch.setattr(engine, "_plan", failing_plan)
    first = lab.run_sweep(SLUG, clock=clock)
    status = {t.variant_index: (t.status, t.message) for t in first.trials}
    assert status[index] == ("failed", "RuntimeError: injected variant error")
    assert all(s == ("ok", None) for i, s in status.items() if i != index)
    assert not first.completed and first.n_terminal_failed == 0

    second = lab.run_sweep(SLUG, clock=clock)
    assert [t.variant_index for t in second.trials] == [index]
    assert second.n_terminal_failed == 1 and second.completed
    state = _state(store)
    assert [v.variant_index for v in state.terminal_failed] == [index]
    assert lab.run_sweep(SLUG, clock=clock).n_planned == 0

    # --rerun gives the terminal-failed variant a fresh count; it now succeeds.
    monkeypatch.setattr(engine, "_plan", real_plan)
    rerun = lab.run_sweep(SLUG, rerun=True, clock=clock)
    assert rerun.n_ok == 4 and rerun.completed and rerun.n_terminal_failed == 0
    assert _state(store).terminal_failed == ()


def test_a_shared_read_failure_fails_every_open_variant_and_never_turns_terminal(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("injected shared read error")

    monkeypatch.setattr(lab._PausingProvider, "listing_ends", failing)
    for _ in range(3):
        outcome = lab.run_sweep(SLUG, clock=clock)
        assert outcome.n_planned == 4
        assert {(t.status, t.message) for t in outcome.trials} == {
            ("failed", lab_queries.SHARED_READ_FAILED)
        }
        assert all("injected shared read error" in error for error in outcome.errors.values())
    state = _state(store)
    assert state.terminal_failed == () and state.state == "incomplete (unrun)"


def test_an_in_window_fact_mid_group_fails_that_group_and_the_next_run_resumes(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = lab._PausingProvider.listing_ends
    inserted: list[bool] = []

    def inserting(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not inserted:
            inserted.append(True)
            self.end_step()
            _insert_bar(store, IN_WINDOW, _close(IN_WINDOW))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(lab._PausingProvider, "listing_ends", inserting)
    first = lab.run_sweep(SLUG, clock=clock)
    groups = _by_group(first)
    status = {t.variant_index: (t.status, t.message) for t in first.trials}
    first_group, second_group = list(groups.values())
    assert {status[i] for i in first_group} == {("failed", registry.STORE_CHANGED_MESSAGE)}
    assert {status[i] for i in second_group} == {("ok", None)}

    monkeypatch.setattr(lab._PausingProvider, "listing_ends", real)
    second = lab.run_sweep(SLUG, clock=clock)
    assert sorted(t.variant_index for t in second.trials) == sorted(first_group)
    assert second.n_ok == 2 and second.completed


def test_a_variants_own_failure_on_changed_data_is_store_changed_not_its_error(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, cadence, top = next(v for v in _variants(store) if v[0] == 1)
    real_plan = engine._plan
    real = lab._PausingProvider.listing_ends
    inserted: list[bool] = []

    def failing_plan(view: Any, settings: Settings, *args: Any, **kwargs: Any) -> Any:
        if settings.schedule.rebalance_cadence == cadence and settings.strategy.top_fraction == top:
            raise RuntimeError("injected variant error")
        return real_plan(view, settings, *args, **kwargs)

    def inserting(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not inserted:
            inserted.append(True)
            self.end_step()
            _insert_bar(store, IN_WINDOW, _close(IN_WINDOW))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(engine, "_plan", failing_plan)
    monkeypatch.setattr(lab._PausingProvider, "listing_ends", inserting)
    outcome = lab.run_sweep(SLUG, clock=clock)
    status = {t.variant_index: t.message for t in outcome.trials}
    assert status[1] == registry.STORE_CHANGED_MESSAGE


def test_an_interrupt_mid_group_closes_the_run_and_leaves_its_trials_unfinished(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(engine, "run_many", interrupted)
    with pytest.raises(KeyboardInterrupt):
        lab.run_sweep(SLUG, clock=clock)
    with _read(store) as conn:
        row = conn.execute(
            "SELECT finished_at IS NOT NULL, completed FROM sweep_runs "
            "ORDER BY sweep_run_id DESC LIMIT 1"
        ).fetchone()
        unfinished = conn.execute(
            "SELECT COUNT(*) FROM trials WHERE trial_id NOT IN (SELECT trial_id FROM trial_results)"
        ).fetchone()
    assert row == (True, False)
    assert unfinished == (2,)
    monkeypatch.undo()
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(store.parent / "none.env"))
    monkeypatch.setenv("STORE__PATH", str(store))
    monkeypatch.setattr(registry, "code_version", lambda repo_dir=None: _CLEAN)
    monkeypatch.setattr(lab_registry, "code_version", lambda repo_dir=None: _CLEAN)
    assert lab.run_sweep(SLUG, clock=clock).n_planned == 4


def test_a_row_after_the_cutoff_inserted_mid_group_fails_nothing(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = lab._PausingProvider.listing_ends
    inserted: list[bool] = []

    def inserting(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not inserted:
            inserted.append(True)
            self.end_step()
            _insert_bar(store, date(2020, 7, 1), _close(date(2020, 7, 1)))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(lab._PausingProvider, "listing_ends", inserting)
    outcome = lab.run_sweep(SLUG, clock=clock)
    assert outcome.n_ok == 4


#: The sweep `_policy_sweep` registers: the fixture sweep with its fixed block at
#: `backtest.delisting_failure_return = "failure_v1"` (#2670, T328d; the key is not a
#: sweepable axis, so a whole sweep carries it).
POLICY_SLUG = "fixture-sweep-policy"


def _policy_sweep(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Register `POLICY_SLUG` on the store at `path`. Two refusals are lifted, as the
    guard under test reads only the frozen value: `load_frozen` refuses
    `backtest.delisting_failure_return` off `none` until T328c wires the engine
    (`NOT_YET_APPLIED_KEYS`; the engine, ignoring the policy today, runs a
    `failure_v1` variant as last-close), and the key is a family rule the fixture
    family fixes at `none` (`_rule_differences`)."""
    real_differences = sweep._rule_differences

    def differences(*args: Any, **kwargs: Any) -> list[str]:
        found = real_differences(*args, **kwargs)
        return [d for d in found if not d.startswith("backtest.delisting_failure_return")]

    monkeypatch.setattr(hypothesis, "NOT_YET_APPLIED_KEYS", frozenset())
    monkeypatch.setattr(sweep, "_rule_differences", differences)
    text = _copy_file(path.parent / "files", SWEEP_SOURCE, EDITS_SMALL).read_text()
    text = text.replace(f'slug = "{SLUG}"', f'slug = "{POLICY_SLUG}"', 1).replace(
        "[grid]\n", '[backtest]\ndelisting_failure_return = "failure_v1"\n\n[grid]\n', 1
    )
    source = path.parent / "files" / f"{POLICY_SLUG}.md"
    source.write_text(text)
    with open_for_write(Settings()) as conn:
        sweep.register(conn, source, Settings(_env_file=None), registered_by="test")


def _insert_exit_evidence(path: Path, table: str, known_at: datetime, security_id: str) -> None:
    """One `delisting_reasons` or `mergers` row known at `known_at`, ingested now, of
    `security_id`, which no variant reads: it moves the data vintage at a cutoff at or after
    `known_at` only under a delisting policy other than `none`."""
    common = {"security_id": security_id, "known_at": known_at, "ingested_at": utc_now()}
    rows: dict[str, dict[str, Any]] = {
        "delisting_reasons": {
            "delisting_form": "25",
            "delisting_class_title": "Common Stock",
            "delisting_exchange": "NYSE",
            "delisting_filed_at": known_at,
            "reason": "performance_failure",
            "reason_evidence_form": "8-K",
            "reason_evidence_accession": "acc-lab-test",
            "reason_source": "eightk_item",
            "reason_known_at": known_at,
            "source": "edgar",
            "provenance": "filing",
        },
        "mergers": {
            "kind": "cash",
            "acquirer_security_id": None,
            "acquiree_symbol": "LABT",
            "acquiree_cusip": "",
            "acquirer_symbol": "",
            "acquirer_cusip": "",
            "share_ratio": None,
            "cash_per_share": 10.0,
            "effective_date": known_at.date(),
            "process_date": known_at.date(),
            "payable_date": None,
            "source_action_id": "lab-test",
            "source": "alpaca",
            "provenance": "action",
        },
    }
    with open_for_write(Settings(_env_file=None, store={"path": str(path)})) as conn:
        insert_row(conn, table, rows[table] | common)


@pytest.mark.parametrize("table", ["delisting_reasons", "mergers"])
@pytest.mark.parametrize(
    ("known_at", "in_window"), [(_close(IN_WINDOW), True), (_close(date(2020, 7, 1)), False)]
)
def test_exit_evidence_mid_group_fails_only_a_policy_variant_known_by_its_cutoff(
    store: Path,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    known_at: datetime,
    in_window: bool,
) -> None:
    """#2670, T328d: a `delisting_reasons` or `mergers` row known by the cutoff,
    ingested mid-group, fails that group of a `failure_v1` sweep `store changed`,
    while the same insertion leaves the `none` fixture sweep `ok`; a row known after
    the cutoff fails neither."""
    _policy_sweep(store, monkeypatch)
    real = lab._PausingProvider.listing_ends
    inserted: list[bool] = []
    runs: list[str] = []

    def inserting(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not inserted:
            inserted.append(True)
            self.end_step()
            _insert_exit_evidence(store, table, known_at, f"SEC_LAB_TEST_{len(runs)}")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(lab._PausingProvider, "listing_ends", inserting)
    for slug, fails in ((SLUG, False), (POLICY_SLUG, in_window)):
        inserted.clear()
        runs.append(slug)
        outcome = lab.run_sweep(slug, clock=clock)
        status = {t.variant_index: (t.status, t.message) for t in outcome.trials}
        first_group, second_group = list(_by_group(outcome).values())
        expected = ("failed", registry.STORE_CHANGED_MESSAGE) if fails else ("ok", None)
        assert {status[i] for i in first_group} == {expected}, slug
        assert {status[i] for i in second_group} == {("ok", None)}, slug


def test_a_one_group_budget_stops_at_the_group_boundary(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_run_many = engine.run_many

    def slow_run_many(*args: Any, **kwargs: Any) -> Any:
        clock.advance(minutes=60)
        return real_run_many(*args, **kwargs)

    monkeypatch.setattr(engine, "run_many", slow_run_many)
    outcome = lab.run_sweep(SLUG, time_budget_minutes=30, clock=clock)
    assert outcome.stopped_by_budget and not outcome.completed
    assert outcome.n_planned == 4 and outcome.n_ok == 2
    with _read(store) as conn:
        row = conn.execute(
            "SELECT n_ok, completed FROM sweep_runs WHERE sweep_run_id = ?",
            [outcome.sweep_run_id],
        ).fetchone()
    assert row == (2, False)
    with pytest.raises(lab_queries.SweepNotCompleteError):
        lab.run_sweep(SLUG, rerun=True, clock=clock)


def _written(path: Path, sweep_run_id: int) -> dict[str, list[tuple[Any, ...]]]:
    """Every result row the sweep run wrote, by table, in a fixed order."""
    trials = "SELECT trial_id FROM sweep_trials WHERE sweep_run_id = ?"
    with _read(path) as conn:
        return {
            table: conn.execute(
                f"SELECT * EXCLUDE (trial_id), trial_id FROM {table} "
                f"WHERE trial_id IN ({trials}) ORDER BY ALL",
                [sweep_run_id],
            ).fetchall()
            for table in ("trial_metrics", "trial_equity", "trial_rebalances")
        }


def test_a_sweep_keeps_no_marking_frames_and_writes_the_same_rows(
    store: Path, template: Path, tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1414: the sweep path keeps no step's marking frame (they grew without bound and
    the OS killed a daily sweep); every written result row equals a run that kept them."""
    real_run_many = engine.run_many
    seen: list[engine.RunManyResults] = []

    def recording(*args: Any, **kwargs: Any) -> engine.RunManyResults:
        out = real_run_many(*args, **kwargs)
        seen.append(out)
        return out

    monkeypatch.setattr(engine, "run_many", recording)
    dropped = lab.run_sweep(SLUG, clock=clock)
    assert dropped.n_ok == 4 and len(seen) == 2
    results = [r for out in seen for levels in out.values() for r in levels.values()]
    assert results and all(r.marking_frames == () for r in results)
    # #1448: a summary-level sweep keeps no position values and no weight rows either.
    assert all(r.position_values.is_empty() and r.weights == () for r in results)

    kept_store = tmp_path / "kept" / "lab.duckdb"
    kept_store.parent.mkdir()
    shutil.copy(template, kept_store)
    monkeypatch.setenv("STORE__PATH", str(kept_store))
    seen.clear()

    def keeping(*args: Any, **kwargs: Any) -> engine.RunManyResults:
        return recording(*args, **{**kwargs, "keep_marking_frames": True, "keep_detail": True})

    monkeypatch.setattr(engine, "run_many", keeping)
    kept = lab.run_sweep(SLUG, clock=FakeClock())
    assert kept.n_ok == 4
    kept_results = [r for out in seen for lv in out.values() for r in lv.values()]
    assert all(r.marking_frames and r.weights for r in kept_results)
    assert kept.sweep_run_id == dropped.sweep_run_id
    rows = _written(store, dropped.sweep_run_id)
    assert all(rows.values())
    assert rows == _written(kept_store, kept.sweep_run_id)


# --- vintage and resumption -----------------------------------------------------


def test_the_stale_and_rerun_cycle(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    n_before = _n(store)
    real_ready = lab._ready_to_start
    calls: list[int] = []

    def insert_between_groups(*args: Any, **kwargs: Any) -> bool:
        calls.append(1)
        if len(calls) == 2:
            _insert_bar(store, IN_WINDOW, _close(IN_WINDOW))
        return real_ready(*args, **kwargs)

    monkeypatch.setattr(lab, "_ready_to_start", insert_between_groups)
    first = lab.run_sweep(SLUG, clock=clock)
    assert first.n_ok == 4 and not first.completed
    first_group = next(iter(_by_group(first).values()))
    state = _state(store)
    assert state.state == "incomplete (stale)"
    assert sorted(v.variant_index for v in state.stale) == sorted(first_group)
    monkeypatch.setattr(lab, "_ready_to_start", real_ready)

    second = lab.run_sweep(SLUG, clock=clock)
    assert sorted(t.variant_index for t in second.trials) == sorted(first_group)
    assert second.completed
    assert _n(store) == n_before + 6  # the stale trials still count in N

    # A --rerun stopped by the budget after one group is finished by a plain run.
    real_run_many = engine.run_many

    def slow_run_many(*args: Any, **kwargs: Any) -> Any:
        clock.advance(minutes=60)
        return real_run_many(*args, **kwargs)

    monkeypatch.setattr(engine, "run_many", slow_run_many)
    stopped = lab.run_sweep(SLUG, rerun=True, time_budget_minutes=30, clock=clock)
    assert stopped.stopped_by_budget and stopped.n_ok == 2 and not stopped.completed
    rerun_group = {t.variant_index for t in stopped.trials}
    awaiting = _state(store)
    assert awaiting.state == "incomplete (stale)"
    assert {v.variant_index for v in awaiting.stale} == {1, 2, 3, 4} - rerun_group
    monkeypatch.setattr(engine, "run_many", real_run_many)
    finishing = lab.run_sweep(SLUG, clock=clock)
    assert {t.variant_index for t in finishing.trials} == {1, 2, 3, 4} - rerun_group
    assert finishing.completed


def test_a_cadence_axis_sweep_is_current_at_each_variants_own_cutoff(
    store: Path, clock: FakeClock
) -> None:
    outcome = lab.run_sweep(SLUG, clock=clock)
    assert outcome.completed
    cadence = {index: c for index, _, c, _ in _variants(store)}
    with _read(store) as conn:
        for trial in outcome.trials:
            (cutoff,) = conn.execute(  # type: ignore[misc]
                "SELECT data_cutoff FROM trials WHERE trial_id = ?", [trial.trial_id]
            ).fetchone()
            assert cutoff.date() == LAST_SESSION[cadence[trial.variant_index]]
    # A fact known between the two cutoffs moves only the later (month_end) cutoff.
    _insert_bar(store, date(2019, 4, 29), _close(date(2019, 4, 29)))
    state = _state(store)
    stale = {v.variant_index for v in state.stale}
    assert stale == {i for i, c in cadence.items() if c == "month_end"}
    rerun = lab.run_sweep(SLUG, clock=clock)
    assert {t.variant_index for t in rerun.trials} == stale and rerun.completed


def test_a_code_vintage_change_reruns_every_variant(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert lab.run_sweep(SLUG, clock=clock).completed
    moved = "f" * 64
    monkeypatch.setattr(registry, "code_tree_sha256", lambda repo_dir=None: moved)
    monkeypatch.setattr(lab_queries, "code_tree_sha256", lambda repo_dir=None: moved)
    assert len(_state(store).stale) == 4
    outcome = lab.run_sweep(SLUG, clock=clock)
    assert outcome.n_ok == 4 and outcome.completed


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_code_tree_sha256_moves_with_source_and_lock_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src" / "tradepartner").mkdir(parents=True)
    (repo / "docs").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "tradepartner" / "mod.py").write_text("x = 1\n")
    (repo / "docs" / "note.md").write_text("doc\n")
    (repo / "tests" / "test_mod.py").write_text("def test(): pass\n")
    (repo / "uv.lock").write_text("lock 1\n")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    base = registry.code_tree_sha256(repo)
    assert base is not None
    (repo / "docs" / "note.md").write_text("doc changed\n")
    (repo / "tests" / "test_mod.py").write_text("def test(): assert True\n")
    cache = repo / "src" / "tradepartner" / "__pycache__"
    cache.mkdir()
    (cache / "mod.cpython-312.pyc").write_bytes(b"\x00")
    assert registry.code_tree_sha256(repo) == base
    (repo / "src" / "tradepartner" / "mod.py").write_text("x = 2\n")
    source_moved = registry.code_tree_sha256(repo)
    assert source_moved != base
    (repo / "src" / "tradepartner" / "mod.py").write_text("x = 1\n")
    (repo / "uv.lock").write_text("lock 2\n")
    assert registry.code_tree_sha256(repo) not in (base, source_moved)


# --- quiet intervals --------------------------------------------------------------


def _quiet(monkeypatch: pytest.MonkeyPatch, seconds_per_variant: float) -> None:
    monkeypatch.setenv("LAB__QUIET_INTERVALS", '[["16:00", "21:00"]]')
    monkeypatch.setenv("LAB__QUIET_WEEKDAYS", "[0, 1, 2, 3, 4]")
    monkeypatch.setenv("LAB__QUIET_TIMEZONE", "America/New_York")
    value = str(seconds_per_variant)
    monkeypatch.setenv(
        "LAB__SECONDS_PER_VARIANT_DEFAULT",
        f'{{"month_end": {value}, "week_end": {value}, "daily": {value}}}',
    )


#: Wednesday 2026-10-07, 15:00 in New York (EDT): an hour before the interval.
WEDNESDAY_1500_NY = datetime(2026, 10, 7, 19, 0, tzinfo=UTC)
INTERVAL_END = datetime(2026, 10, 8, 1, 0, tzinfo=UTC)  # 21:00 EDT


class _Connections:
    """A recording connection factory: how many read-only connections are open."""

    def __init__(self) -> None:
        self.open = 0
        self.opened = 0


def _recording_connections(monkeypatch: pytest.MonkeyPatch) -> _Connections:
    record = _Connections()
    real = lab.open_read_only

    @contextmanager
    def recording(settings: Settings) -> Iterator[duckdb.DuckDBPyConnection]:
        record.open += 1
        record.opened += 1
        try:
            with real(settings) as conn:
                yield conn
        finally:
            record.open -= 1

    monkeypatch.setattr(lab, "open_read_only", recording)
    return record


def test_a_group_running_into_an_interval_pauses_with_no_connection_or_row(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet(monkeypatch, seconds_per_variant=60.0)
    clock = FakeClock(WEDNESDAY_1500_NY)
    connections = _recording_connections(monkeypatch)
    real_at = lab.StoreProvider._at
    # The run order of the read groups follows the variants' `params_sha256` order, which
    # moves whenever a frozen key lands (T210's `costs.*` keys reorder them). So the pause
    # point comes from the groups `expand_grid` returns, not from a step count: the clock
    # jumps to the interval's start on the second group's first step, and every group
    # has more than one step, so the pause always falls inside that group.
    settings = Settings()
    sweep_file = sweep.parse_sweep_file(
        _copy_file(store.parent / "grid", SWEEP_SOURCE, EDITS_SMALL), settings
    )
    groups = sweep.read_groups(sweep.expand_grid(sweep_file, settings))
    assert len(groups) >= 2
    first_group = len(groups[0])
    interval_start = WEDNESDAY_1500_NY + timedelta(hours=1)  # 16:00 EDT

    opened: list[int] = []
    real_open = registry.open_trial

    def counting_open(*args: Any, **kwargs: Any) -> registry.TrialHandle:
        opened.append(1)
        return real_open(*args, **kwargs)

    monkeypatch.setattr(registry, "open_trial", counting_open)

    paused: list[tuple[int, dict[str, int]]] = []
    resumed: list[dict[str, int]] = []

    def stepping(self: Any, t: datetime) -> Any:
        if self._conn is None or self._step_t != t:
            if len(resumed) < len(paused):
                resumed.append(_counts(store))  # the first step after a pause
            clock.advance(minutes=1)  # each step takes a minute
            if len(opened) > first_group and clock.now() < interval_start:
                clock.t = interval_start  # the second group's first step runs into it
        return real_at(self, t)

    monkeypatch.setattr(lab.StoreProvider, "_at", stepping)

    def on_sleep(seconds: float) -> None:
        paused.append((connections.open, _counts(store)))

    clock.on_sleep = on_sleep
    outcome = lab.run_sweep(SLUG, clock=clock)
    assert outcome.n_ok == 4 and outcome.completed
    assert paused, "the run never paused"
    assert len(paused) == len(resumed) == 1
    open_connections, at_pause = paused[0]
    assert open_connections == 0
    assert resumed[0] == at_pause  # nothing was written while paused
    # The pause fell inside the second group: its trials open, no result written.
    assert at_pause["trials"] - at_pause["trial_results"] == 2
    assert clock.now() >= INTERVAL_END


def test_a_group_that_would_end_inside_an_interval_waits_for_it_to_end(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet(monkeypatch, seconds_per_variant=45 * 60.0)  # 90 minutes per group of two
    clock = FakeClock(WEDNESDAY_1500_NY)
    opened_at: list[datetime] = []
    real_open = registry.open_trial

    def recording_open(*args: Any, **kwargs: Any) -> registry.TrialHandle:
        opened_at.append(clock.now())
        return real_open(*args, **kwargs)

    monkeypatch.setattr(registry, "open_trial", recording_open)
    outcome = lab.run_sweep(SLUG, clock=clock)
    assert outcome.n_ok == 4
    assert opened_at and min(opened_at) >= INTERVAL_END


def test_a_group_longer_than_the_longest_gap_starts_at_once(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet(monkeypatch, seconds_per_variant=10 * 24 * 3600.0)
    clock = FakeClock(WEDNESDAY_1500_NY)
    opened_at: list[datetime] = []
    real_open = registry.open_trial

    def recording_open(*args: Any, **kwargs: Any) -> registry.TrialHandle:
        opened_at.append(clock.now())
        return real_open(*args, **kwargs)

    monkeypatch.setattr(registry, "open_trial", recording_open)
    outcome = lab.run_sweep(SLUG, time_budget_minutes=60 * 24 * 30, clock=clock)
    assert outcome.n_ok == 4
    assert opened_at[0] == WEDNESDAY_1500_NY


# --- text check -------------------------------------------------------------------

#: The SQL verbs as SQL writes them (upper case, a whole word); prose such as "drops"
#: or "deletes" in a docstring is not SQL.
_DESTRUCTIVE = re.compile(r"\b(DROP|DELETE|TRUNCATE|VACUUM)\b")
_NO_DESTRUCTIVE_SQL = (
    "backtest/lab.py",
    "backtest/sweep_report.py",
    "backtest/promotion.py",
    "backtest/quiet.py",
    "store/lab_registry.py",
    "store/lab_queries.py",
    "store/registry.py",
)


@pytest.mark.parametrize("relative", _NO_DESTRUCTIVE_SQL)
def test_no_lab_module_drops_deletes_truncates_or_vacuums(relative: str) -> None:
    path = Path(__file__).resolve().parents[2] / "src" / "tradepartner" / relative
    if not path.exists():
        pytest.skip(f"{relative} is not built yet")
    found = _DESTRUCTIVE.findall(path.read_text())
    assert found == [], f"{relative} contains {found}"


def test_a_sweep_whose_fixed_block_sets_a_delay_tags_every_variant_row(
    store: Path, tmp_path: Path, clock: FakeClock
) -> None:
    """T217b: `strategy.signal_delay_sessions = 1` in the fixed block writes
    `signal_delay=1` on every variant's `trials.note`; the plain sweep's rows keep a
    NULL note."""
    delayed = _copy_file(
        tmp_path / "delayed",
        SWEEP_SOURCE,
        (
            *EDITS_SMALL,
            ('slug = "fixture-sweep"', 'slug = "fixture-sweep-delay"'),
            ("signal_total_return = true", "signal_total_return = true\nsignal_delay_sessions = 1"),
            ('"schedule.rebalance_cadence" = ["month_end", "week_end"]\n', ""),
            (
                'signal_anchor = "month_end"',
                'signal_anchor = "month_end"\nrebalance_cadence = "month_end"',
            ),
        ),
    )
    delayed = delayed.rename(delayed.with_name("fixture-sweep-delay.md"))
    with open_for_write(Settings()) as conn:
        sweep.register(conn, delayed, Settings(_env_file=None), registered_by="test")
    plain = lab.run_sweep(SLUG, clock=clock)
    shocked = lab.run_sweep("fixture-sweep-delay", clock=clock)

    assert shocked.n_ok == 2 and len(shocked.trials) == 2
    with _read(store) as conn:

        def notes(outcome: lab.SweepRunOutcome) -> list[tuple[Any]]:
            return conn.execute(
                "SELECT note FROM trials WHERE trial_id IN (SELECT UNNEST(?)) ORDER BY trial_id",
                [[t.trial_id for t in outcome.trials]],
            ).fetchall()

        assert notes(shocked) == [("signal_delay=1",)] * 2
        assert notes(plain) == [(None,)] * 4


# --- delisting exit coverage (plan T329, #2670) ----------------------------------------


def test_every_variant_gets_its_exit_coverage_from_one_read_per_group_and_the_grid_shows_it(
    store: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under `none`, each run variant's base level gets the three coverage counts at its
    last rebalance session, from one `delisting_reasons` read per read group at the
    group's cutoff, and the sweep report's grid row shows the unknown count and share.
    The shrunk window books no delisting exit, so the engine's results are given one
    (SEC_TRANSFER's Form 25, decided at the 2019-03-29 read); its bankruptcy reason is
    known after that read but by every cutoff."""
    filed_at = datetime(2018, 10, 23, 20, 30, tzinfo=UTC)
    known_at = _close(date(2019, 4, 15))
    with open_for_write(Settings(_env_file=None, store={"path": str(store)})) as conn:
        insert_row(
            conn,
            "delisting_reasons",
            {
                "security_id": "SEC_TRANSFER",
                "delisting_form": "25",
                "delisting_class_title": "Common Stock",
                "delisting_exchange": "NYSE",
                "delisting_filed_at": filed_at,
                "reason": "bankruptcy",
                "reason_evidence_form": "8-K",
                "reason_evidence_accession": "acc-lab-coverage",
                "reason_source": "eightk_item",
                "reason_known_at": known_at,
                "known_at": known_at,
                "ingested_at": utc_now(),
                "source": "edgar",
                "provenance": "filing",
            },
        )
    booked = engine.DelistingExit(
        security_id="SEC_TRANSFER",
        read_time=_close(date(2019, 3, 29)),
        end_session=date(2018, 10, 31),
        exchange="NYSE",
        delisting_form="25",
        delisting_filed_at=filed_at,
    )
    real_run_many = engine.run_many

    def run_many(*args: Any, **kwargs: Any) -> engine.RunManyResults:
        results = real_run_many(*args, **kwargs)
        for levels in results.values():
            for level, result in levels.items():
                levels[level] = replace(result, delisting_exits=(booked,))
        return results

    real = lab._PausingProvider.delisting_reasons
    reads: list[tuple[datetime, list[str]]] = []

    def spy(self: Any, t: datetime, ids: Any) -> Any:
        reads.append((t, list(ids)))
        return real(self, t, ids)

    monkeypatch.setattr(engine, "run_many", run_many)
    monkeypatch.setattr(lab._PausingProvider, "delisting_reasons", spy)
    outcome = lab.run_sweep(SLUG, clock=clock)

    assert {t.status for t in outcome.trials} == {"ok"}
    assert sorted(t for t, _ in reads) == sorted(
        _close(session) for session in LAST_SESSION.values()
    )
    assert all(ids == ["SEC_TRANSFER"] for _, ids in reads)
    with _read(store) as conn:
        rows = conn.execute(
            "SELECT trial_id, session, name, value FROM trial_rebalance_counts "
            "WHERE name LIKE 'n_exit_coverage%'"
        ).fetchall()
        last = dict(
            conn.execute(
                "SELECT trial_id, max(session) FROM trial_rebalances GROUP BY trial_id"
            ).fetchall()
        )
        report = sweep_report.sweep_report(conn, SLUG)
    by_trial: dict[int, dict[str, int]] = {}
    for trial_id, session, name, value in rows:
        assert session == last[trial_id]
        by_trial.setdefault(trial_id, {})[name] = value
    expected = {
        "n_exit_coverage_exits": 1,
        "n_exit_coverage_unknown": 0,
        "n_exit_coverage_after_read": 1,
    }
    ran = {t.trial_id for t in outcome.trials}
    assert {k: v for k, v in by_trial.items() if k in ran} == dict.fromkeys(ran, expected)
    assert [(r.exit_coverage_unknown, r.exit_coverage_exits) for r in report.rows] == [
        (0, 1)
    ] * len(report.rows)
    assert {r.exit_coverage_unknown_share for r in report.rows} == {0.0}
