"""Shared test fixtures (T4): no-network enforcement and the fixture store.

- `_no_network` (autouse) makes every test fail loudly instead of silently
  reaching the internet: `tests, on every PR, run against the fixture
  universe with the network disabled` (spec "Users & usage"). Tests marked
  `network` (T2's client smoke tests) are skipped in CI, not exempted
  here — this fixture blocks the socket layer regardless of markers, so a
  network test must mock instead of relying on being unmarked. Both
  `socket.socket.connect` (raises) and `.connect_ex` (returns a nonzero
  errno instead of raising — its normal contract) are patched, since a
  library may use either.
- `load_universe_fixtures` (used by `fixture_store`, also called directly
  by `tests/test_fixture_loader.py`) loads every `<table>.csv` under a
  fixtures directory into the store table of the same name — generic over
  `schema.TABLE_NAMES`, so `statement_facts.csv` (#660, T76) loads the
  same way as every other fixture CSV, with no code change here. It also
  creates `store_markers` and writes the `fixture` marker row
  (`lab_schema.write_fixture_marker`; strategy-lab spec, Definitions, Fixture
  marker), so every fixture store and every temp-file copy built through it
  (`fixture_store_path`, the `backtest-runner`'s) carries the marker the real
  store never has.
- `lab_store` is `fixture_store` with `lab_schema.apply_lab_schema` applied
  (strategy-lab plan T101); `mark_pre_lab` is the one writer of
  `pre_lab_hypotheses` outside the lab migration.
- `fixture_store` opens a private copy of a per-worker template store with
  the schema and `tests/fixtures/universe/` loaded.
- `_reset_edgar_rate_limit_block` (autouse) clears `edgar_raw`'s
  process-wide rate-limit block (#761), so a test that ends inside a
  persistent `403` cannot make a later test's first `403` fail fast.
- `settings` returns a `Settings` pointed at a tmp-path store file, with no
  `.env` loaded, for tests that need `Settings` rather than a live
  connection (e.g. `store.db` lock/retry tests).
- `_single_threaded_duckdb` (autouse, session) makes every `duckdb.connect`
  in the test process default to `threads=1` (#953): see its docstring.
- `NO_ENV_FILE` and `_no_real_env_file` (autouse, session) keep the real
  `.env` out of the test process (#3623): this module points
  `TRADEPARTNER_ENV_FILE` at a path that does not exist as soon as it is
  imported, and the fixture fails the run if a test leaks a change to it.
  `REAL_ENV_FILE` is a tripwire: any pydantic-settings read of the project
  `.env`, by any route, fails the test that asked for it; a child process
  started with an explicit `env` gets the override put back.
"""

from __future__ import annotations

import csv
import errno
import faulthandler
import fnmatch
import functools
import hashlib
import os
import re
import shutil
import socket
import subprocess
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import duckdb
import pytest
from _pytest.faulthandler import fault_handler_stderr_fd_key
from pydantic_settings import DotEnvSettingsSource

from tradepartner.adapters import edgar_raw
from tradepartner.config import Settings
from tradepartner.store import lab_schema, schema
from tradepartner.store.db import configure_connection, utc_now

# Tests never load the real `.env`: the supported override points at a path that does not exist.
# Set at import, not in a fixture: collection can already construct `Settings`, and every xdist
# worker imports this file. Unconditional, because an override exported in the shell is the same
# leak. Child processes inherit it through `os.environ`.
NO_ENV_FILE = Path(__file__).resolve().parent / "no-such-dir" / "absent.env"
os.environ["TRADEPARTNER_ENV_FILE"] = str(NO_ENV_FILE)

# The project `.env` (`config._default_env_file`'s fallback). The override above stops the usual
# route; this tripwire stops every other one: `book_actions.live_settings` names the file
# explicitly, and a test can delete the override with a computed key. Every `.env` read in
# pydantic-settings goes through `DotEnvSettingsSource._read_env_files`, so a test that even asks
# for this path fails, whether or not the file exists (CI has none, the owner's laptop does).
# Network tests (`RUN_NETWORK_TESTS=1`) therefore get keys only from the shell, never `.env`.
REAL_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
_read_env_files = DotEnvSettingsSource._read_env_files


def names_the_real_env_file(candidate: str | os.PathLike[str], real: Path | None = None) -> bool:
    """Whether `candidate` is the project `.env` (`real`, default `REAL_ENV_FILE`) by
    its spelled path, its resolved path (symlinks), or the same file on disk (hard
    links, a different-case name on a case-insensitive volume) (#3623)."""
    real = REAL_ENV_FILE if real is None else real
    path = Path(candidate).expanduser()
    if path.absolute() == real or path.resolve() == real.resolve():
        return True
    try:
        return os.path.samefile(path, real)
    except OSError:  # either file is missing: no shared inode to compare
        return False


def _env_files_named(env_file: object) -> list[str | os.PathLike[str]]:
    if env_file is None:
        return []
    if isinstance(env_file, (str, os.PathLike)):
        return [env_file]
    return cast(list[str | os.PathLike[str]], list(env_file))  # type: ignore[call-overload]


def _guarded_read_env_files(self: DotEnvSettingsSource) -> Any:
    for path in _env_files_named(self.env_file):
        if names_the_real_env_file(path):
            pytest.fail(
                f"a test asked pydantic-settings to read the real {REAL_ENV_FILE} (#3623); "
                "write a stand-in under tmp_path and point TRADEPARTNER_ENV_FILE or "
                "book_actions.PROJECT_ROOT at it",
                pytrace=True,
            )
    return _read_env_files(self)


DotEnvSettingsSource._read_env_files = _guarded_read_env_files  # type: ignore[method-assign]

# A child process does not load this conftest, so the tripwire does not reach it, and code such
# as `book_actions.kill` and the lab spawn build the child's `env` without the override on
# purpose. A child started with an explicit `env` that lacks the override, or names the project
# `.env` in it, gets `NO_ENV_FILE` put back. A child with no `env` inherits `os.environ`, which
# already holds it.
_popen_init = subprocess.Popen.__init__
_POPEN_ENV_POSITION = 10  # Popen(args, bufsize, executable, stdin, stdout, stderr,
#                           preexec_fn, close_fds, shell, cwd, env, ...)


def guard_child_env(env: Any) -> Any:
    """`env` with `TRADEPARTNER_ENV_FILE` pointing at `NO_ENV_FILE` unless it already
    names a file other than the project `.env`; `None` (inherit) is returned as is."""
    if env is None:
        return None
    named = env.get("TRADEPARTNER_ENV_FILE")
    if named and not names_the_real_env_file(named):
        return env
    guarded = dict(env)
    guarded["TRADEPARTNER_ENV_FILE"] = str(NO_ENV_FILE)
    return guarded


def _guarded_popen_init(self: Any, *args: Any, **kwargs: Any) -> None:
    if len(args) > _POPEN_ENV_POSITION:
        args = (
            *args[:_POPEN_ENV_POSITION],
            guard_child_env(args[_POPEN_ENV_POSITION]),
            *args[_POPEN_ENV_POSITION + 1 :],
        )
    elif "env" in kwargs:
        kwargs["env"] = guard_child_env(kwargs["env"])
    _popen_init(self, *args, **kwargs)


subprocess.Popen.__init__ = _guarded_popen_init  # type: ignore[method-assign]

_FIXTURES_UNIVERSE_DIR = Path(__file__).parent / "fixtures" / "universe"
_FIXTURES_CHAINS_DIR = _FIXTURES_UNIVERSE_DIR / "chains"
_ORIGINAL_SCHEMA_ATTRIBUTES = vars(schema).copy()


@pytest.fixture(autouse=True)
def _legacy_schema_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep existing seeded older-store migration tests on their intended path."""
    monkeypatch.setattr(schema, "_ALLOW_MIGRATION", True)


# CI shards pytest across N parallel jobs (#1112); this keeps the same test run as
# one process, just split into N invocations with no new dependency. Weight is each
# unit's estimated CPU seconds (`call` + `setup` + `teardown`, summed when a unit covers
# several items); a shard's wall clock is roughly its weight sum / 4 (`-n auto` on 4 vCPU).
# Re-measured in #2368 from the `--durations=0 --durations-min=1.0` tables ci.yml prints, on
# CI runs 40580557479, 40580538253 and 40577662474 (2026-10-27): the 2026-10-20 table (#2036)
# had drifted (shard 0 ran 14.2 min median against 6.5 for shard 5). Tests under 1 s are not
# printed, and they are most of the CPU time: each shard's unprinted remainder (pytest wall x 4
# minus the printed sum) was spread over the shard's units by collected test count, then each
# unit was averaged over the three runs. Units of 60 s or more are listed; everything else
# defaults to `_DEFAULT_TEST_FILE_WEIGHT`, the mean of the unlisted units. The estimate is
# crude, so re-measure from the next full run's tables if shard wall clocks drift apart again.
# A stale weight still balances fine: it only shifts which shard a unit lands on, never which
# tests run. T216 (#1803) split four truncation-heavy tests into `PROBE_CHUNKS` chunks each.
#
# A unit is normally a whole file (see `_shard_unit`): a file's module/session-scoped
# fixtures then build at most once per shard. tests/lookahead/test_backtest_invariance.py
# is the one exception (`_SPLIT_BY_TEST` below): a real CI run at file-granularity put it
# alone in its own shard and it still took 17-18 min (3-5x its next-heaviest sibling),
# because its few parametrized cases don't share fixtures across cadences anyway (each
# `[month_end]`/`[daily]`/`[week_end]` variant pays its own ~60-200s setup — confirmed
# from this same profiling run) and xdist's scheduler happened to stack several of them
# on one worker. Splitting it by test, keyed by nodeid below, loses nothing a whole-file
# bucket would have saved and lets those cases land on different shards.
_HEAVY_TEST_FILE_WEIGHTS: dict[str, float] = {
    "tests/test_health.py": 1163.0,
    "tests/lookahead/test_gap_invariance.py": 937.4,
    "tests/lookahead/test_asof_invariance.py": 695.2,
    "tests/lookahead/test_backtest_plan_timing.py": 604.9,
    "tests/store/test_registry.py": 588.1,
    "tests/execution/test_crash_resume.py": 456.4,
    "tests/execution/test_run_exits.py": 440.5,
    "tests/lookahead/test_universe_invariance.py": 426.8,
    "tests/backtest/test_results.py": 398.8,
    "tests/backtest/test_run.py": 370.0,
    "tests/backtest/test_lab.py": 350.0,
    "tests/execution/test_run_marks.py": 331.7,
    "tests/execution/test_run_trade.py": 328.4,
    "tests/lookahead/test_universe_rank.py": 324.8,
    "tests/execution/test_run_stop.py": 282.5,
    "tests/oracle/test_bt_oracle.py": 270.5,
    "tests/execution/test_run_core.py": 267.1,
    "tests/test_llm_boundary.py": 267.0,
    "tests/execution/test_reconcile_run.py": 248.7,
    "tests/execution/test_drills.py": 247.2,
    "tests/test_ingest.py": 224.9,
    "tests/test_cli_sweep.py": 202.6,
    "tests/test_config.py": 185.5,
    "tests/test_cli_paper.py": 181.4,
    "tests/backtest/test_engine.py": 177.1,
    "tests/backtest/test_engine_many.py": 176.5,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[week_end-1]": 173.2,
    "tests/execution/test_wrapper_phases.py": 172.4,
    "tests/test_backfill.py": 170.2,
    "tests/test_cli_backtest.py": 169.9,
    "tests/execution/test_resume.py": 166.9,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[month_end-1]": 161.4,
    "tests/lookahead/test_filing_events.py": 154.8,
    "tests/execution/test_ops.py": 154.2,
    "tests/backtest/test_engine_delay.py": 153.9,
    "tests/adapters/test_alpaca_prices.py": 152.6,
    "tests/store/test_schema.py": 152.0,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[month_end-0]": 151.5,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[month_end-1]": 149.4,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[month_end-2]": 147.4,
    "tests/execution/test_window_settle_gate.py": 137.2,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[week_end-2]": 136.4,
    "tests/lookahead/test_check_only_inputs.py": 131.3,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[momentum-turnover-1]": 129.6,
    "tests/backtest/test_costs.py": 122.5,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[momentum-turnover-1]": 120.5,
    "tests/execution/test_missing_candidate_bar.py": 119.8,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[month_end-0]": 119.5,
    "tests/dashboard/test_health_page.py": 118.3,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[daily-0]": 117.9,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[month_end-2]": 116.5,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[week_end-0]": 116.5,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[daily-1]": 114.1,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[momentum-turnover-0]": 113.4,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[combined-1]": 113.2,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[daily-0]": 111.5,
    "tests/test_cli.py": 111.5,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[combined-1]": 111.4,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[momentum-turnover-0]": 107.7,
    "tests/execution/test_window_start.py": 107.1,
    "tests/execution/test_window_stop.py": 102.6,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[daily-2]": 102.6,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[week_end-2]": 100.4,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[combined-0]": 100.2,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[week_end-1]": 99.8,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[combined-2]": 99.7,
    "tests/execution/test_run_plan.py": 98.8,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[daily-1]": 96.9,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[combined-0]": 95.0,
    "tests/execution/test_wrapper_skips.py": 91.5,
    "tests/store/test_journal_schema.py": 91.3,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[daily-2]": 90.6,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_revisions_known_after_t_i_leave_run_to_t_i_unchanged[month_end]": 90.6,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[momentum-turnover-2]": 86.4,
    "tests/execution/test_breaks.py": 85.4,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[momentum-turnover-2]": 83.7,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[profitability-1]": 83.6,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[week_end-0]": 82.4,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_revisions_known_after_t_i_leave_run_to_t_i_unchanged[week_end]": 82.0,
    "tests/backtest/test_sweep_register.py": 81.2,
    "tests/adapters/test_edgar.py": 79.7,
    "tests/execution/test_accept_rejections_boundary.py": 79.7,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[profitability-2]": 79.6,
    "tests/store/test_journal.py": 79.4,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[profitability-1]": 74.5,
    "tests/store/test_delistings.py": 72.0,
    "tests/adapters/test_broker_types.py": 71.7,
    "tests/adapters/test_fake_broker.py": 71.4,
    "tests/dashboard/test_book_page.py": 71.3,
    "tests/adapters/test_fixture_prices.py": 71.0,
    "tests/backtest/test_hypothesis.py": 71.0,
    "tests/execution/test_collect.py": 70.3,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[combined-2]": 70.1,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[profitability-2]": 69.3,
    "tests/execution/test_planning.py": 68.8,
    "tests/backtest/test_engine_placebo.py": 68.6,
    "tests/store/test_master.py": 67.9,
    "tests/execution/test_risk.py": 66.9,
    "tests/adapters/test_edgar_fsn.py": 66.5,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_prefix_invariance_at_every_rebalance[profitability-0]": 65.1,
    "tests/adapters/test_alpaca_broker.py": 64.1,
    "tests/execution/test_run_fill_band.py": 63.9,
    "tests/lookahead/test_backtest_invariance.py::"
    "test_truncation_invariance_at_every_rebalance[profitability-0]": 63.4,
    "tests/store/test_asof.py": 61.9,
    "tests/backtest/test_holdout.py": 61.1,
}
_DEFAULT_TEST_FILE_WEIGHT = 14.0

# The speed tier (#3647): a unit at or above this weight is marked `slow` at collection
# (`pytest_itemcollected`), so `uv run pytest -m "not slow"` is the quick part of the
# suite. This one constant decides the tier; there is no second list of slow files.
# Measured on main 0c4d7f9f (2026-11-20), this table against `pytest --collect-only -q`
# (19,214 tests, an estimated 23,625 CPU-s):
#
#   threshold (s)           slow units  slow tests  fast tests      fast share of CPU-s
#   60 (every listed unit)  105         8,107       11,107 (58%)    5,278 (22%)
#   100                     64          5,049       14,165 (74%)    8,466 (36%)
#   200                     22          1,901       17,313 (90%)    14,198 (60%)
_SLOW_UNIT_WEIGHT_S = 60.0

# Files bucketed by individual test (nodeid) rather than as a whole file — see the
# comment on `_HEAVY_TEST_FILE_WEIGHTS` above. Keep this list short: splitting a file
# that *does* share an expensive module/session fixture across its tests would make
# that fixture rebuild once per shard its tests land in, instead of once overall.
_SPLIT_BY_TEST: frozenset[str] = frozenset({"tests/lookahead/test_backtest_invariance.py"})

_SHARD_INDEX_ENV = "PYTEST_SHARD_INDEX"
_SHARD_COUNT_ENV = "PYTEST_SHARD_COUNT"

# An ISO-8601 UTC offset ("+00:00", "+0000", "-05:00") or a literal "Z"
# suffix. Deliberately strict: a fixture author who forgets the offset
# gets a loud failure here, not a silently-wrong instant (DuckDB itself
# accepts an offset-less timestamp string without complaint — see
# store.db's module docstring).
_TZ_OFFSET_PATTERN = re.compile(r"(Z|[+-]\d{2}:?\d{2})$")

# A bare calendar date, nothing else. DuckDB casts a datetime-looking
# string ("2020-01-02 23:30:00") to DATE without complaint, silently
# discarding the time-of-day — a session is a calendar day, not an
# instant (see calendar.py), so a fixture author who pastes a timestamp
# into a DATE column gets a loud failure here instead.
_BARE_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_TIMESTAMPTZ_TYPE = "TIMESTAMP WITH TIME ZONE"
_DATE_TYPE = "DATE"


def shard_assignment(units: Iterable[str], shard_count: int) -> dict[str, int]:
    """Deterministically bucket shard units into ``shard_count`` shards (#1112).

    A unit is normally a whole file path; for the few files in `_SPLIT_BY_TEST` it's
    one test's nodeid instead (see `_shard_unit`) — this function doesn't care which,
    it just balances whatever strings it's given by weight.

    Greedy longest-processing-time bin packing: units are sorted heaviest-first (ties
    broken by the unit string itself, for a result that doesn't depend on set/hash
    iteration order) from `_HEAVY_TEST_FILE_WEIGHTS` (default weight for everything
    else) and each goes to the shard currently holding the least weight, lowest index
    breaking ties.

    Pure and total: every unit gets exactly one shard index in ``[0, shard_count)``,
    and the mapping depends only on the input set, not on the order items were
    collected in.
    """
    if shard_count < 1:
        raise ValueError(f"shard_count must be >= 1, got {shard_count}")
    loads = [0.0] * shard_count
    assignment: dict[str, int] = {}
    ordered = sorted(
        set(units),
        key=lambda u: (-_HEAVY_TEST_FILE_WEIGHTS.get(u, _DEFAULT_TEST_FILE_WEIGHT), u),
    )
    for unit in ordered:
        weight = _HEAVY_TEST_FILE_WEIGHTS.get(unit, _DEFAULT_TEST_FILE_WEIGHT)
        shard = min(range(shard_count), key=lambda i: (loads[i], i))
        assignment[unit] = shard
        loads[shard] += weight
    return assignment


def _shard_settings() -> tuple[int, int] | None:
    count_raw = os.environ.get(_SHARD_COUNT_ENV)
    index_raw = os.environ.get(_SHARD_INDEX_ENV)
    if not count_raw or not index_raw:
        return None
    count, index = int(count_raw), int(index_raw)
    if count < 1 or not 0 <= index < count:
        raise ValueError(f"invalid shard {index} of {count}")
    return count, index


def _candidate_test_files(config: pytest.Config) -> set[str]:
    """Expand pytest's input paths without importing their test modules."""
    patterns = config.getini("python_files")
    excluded = config.getini("norecursedirs")

    def traversable(root: str, directory: str) -> bool:
        relative = (Path(root) / directory).relative_to(config.rootpath).as_posix()
        return not directory.startswith(".") and not any(
            fnmatch.fnmatch(directory, pattern) or fnmatch.fnmatch(relative, pattern)
            for pattern in excluded
        )

    result: set[str] = set()
    for arg in config.args:
        path = Path(str(arg).split("::", 1)[0])
        if not path.is_absolute():
            path = config.invocation_params.dir / path
        if path.is_file():
            if path.suffix == ".py":
                result.add(path.resolve().relative_to(config.rootpath).as_posix())
            continue
        if not path.is_dir():
            continue
        for root, dirs, files in os.walk(path):
            dirs[:] = sorted(directory for directory in dirs if traversable(root, directory))
            for name in sorted(files):
                if any(fnmatch.fnmatch(name, pattern) for pattern in patterns):
                    candidate = (Path(root) / name).resolve()
                    result.add(candidate.relative_to(config.rootpath).as_posix())
    return result


@functools.cache
def _whole_file_assignment(config: pytest.Config, count: int) -> dict[str, int]:
    files = _candidate_test_files(config) - _SPLIT_BY_TEST
    return shard_assignment(files, count)


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Avoid importing whole test files assigned to another shard."""
    settings = _shard_settings()
    if settings is None or not collection_path.is_file():
        return None
    count, index = settings
    try:
        relative = collection_path.resolve().relative_to(config.rootpath).as_posix()
    except ValueError:
        return None
    if relative in _SPLIT_BY_TEST:
        return None
    assignment = _whole_file_assignment(config, count)
    if relative in assignment and assignment[relative] != index:
        return True
    return None


def _shard_unit(item: pytest.Item, rootdir: Path) -> str:
    """This item's bucketing key: its file, or its own nodeid for `_SPLIT_BY_TEST`."""
    rel = item.path.relative_to(rootdir).as_posix()
    return item.nodeid if rel in _SPLIT_BY_TEST else rel


def is_slow_unit(unit: str) -> bool:
    """Whether a shard unit (a file, or a `_SPLIT_BY_TEST` node id) is in the slow tier."""
    return _HEAVY_TEST_FILE_WEIGHTS.get(unit, _DEFAULT_TEST_FILE_WEIGHT) >= _SLOW_UNIT_WEIGHT_S


def pytest_itemcollected(item: pytest.Item) -> None:
    """Mark every item of a heavy shard unit `slow` (#3647).

    This hook, not `pytest_collection_modifyitems`: it runs as each item is collected,
    before pytest's own `-m` deselection, so `-m "not slow"` sees the mark. The shard
    bucketing is untouched.
    """
    if is_slow_unit(_shard_unit(item, item.config.rootpath)):
        item.add_marker(pytest.mark.slow)


def _order_shard_items(items: list[pytest.Item], rootdir: Path) -> None:
    """Run heavier shard units first, preserving collection order within each unit."""

    def priority(item: pytest.Item) -> tuple[float, str]:
        unit = _shard_unit(item, rootdir)
        return (-_HEAVY_TEST_FILE_WEIGHTS.get(unit, _DEFAULT_TEST_FILE_WEIGHT), unit)

    items.sort(key=priority)


def _timeout_seconds(item: pytest.Item) -> float:
    """The pytest-timeout limit for `item`, in its own precedence: the
    `timeout` mark, else `--timeout`, else the ini."""
    mark = item.get_closest_marker("timeout")
    if mark is not None and mark.args:
        return float(mark.args[0])
    if mark is not None and "timeout" in mark.kwargs:
        return float(mark.kwargs["timeout"])
    option = item.config.getoption("timeout", None)
    if option is not None:
        return float(option)
    return float(item.config.getini("timeout") or 0.0)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    """Dump every thread's stack a few seconds before pytest-timeout fires
    (#3039). The thread method writes its dump through captured stderr and
    then kills the xdist worker, so CI showed only "node down"; faulthandler
    writes to pytest's own copy of the real stderr, which reaches the log,
    and does not exit (pytest-timeout still ends the test)."""
    timeout = _timeout_seconds(item)
    fd = item.config.stash.get(fault_handler_stderr_fd_key, None)
    armed = timeout > 0 and fd is not None
    if armed:
        assert fd is not None
        faulthandler.dump_traceback_later(max(timeout - 5.0, timeout * 0.8), file=fd)
    try:
        yield
    finally:
        if armed:
            faulthandler.cancel_dump_traceback_later()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep only this shard's items, when CI sets `PYTEST_SHARD_INDEX`/`_COUNT` (#1112).

    No-op when either is unset, so a local `uv run pytest` and `ready_pr.py`'s
    targeted runs are unaffected. Bucketing is by test file (`shard_assignment`) for
    all but a short, explicit list of files (`_SPLIT_BY_TEST`) confirmed not to share
    expensive fixtures across their own tests; every other file's fixtures still build
    at most once per shard.
    """
    settings = _shard_settings()
    if settings is None:
        return
    shard_count, shard_index = settings
    rootdir = config.rootpath
    assignment = (
        _whole_file_assignment(config, shard_count).copy()
        if hasattr(config, "args")
        else shard_assignment({_shard_unit(item, rootdir) for item in items}, shard_count)
    )
    loads = [0.0] * shard_count
    for unit, shard in assignment.items():
        loads[shard] += _HEAVY_TEST_FILE_WEIGHTS.get(unit, _DEFAULT_TEST_FILE_WEIGHT)
    split_units = sorted(
        {
            _shard_unit(item, rootdir)
            for item in items
            if _shard_unit(item, rootdir) not in assignment
        },
        key=lambda unit: (-_HEAVY_TEST_FILE_WEIGHTS.get(unit, _DEFAULT_TEST_FILE_WEIGHT), unit),
    )
    for unit in split_units:
        shard = min(range(shard_count), key=lambda i: (loads[i], i))
        assignment[unit] = shard
        loads[shard] += _HEAVY_TEST_FILE_WEIGHTS.get(unit, _DEFAULT_TEST_FILE_WEIGHT)
    kept: list[pytest.Item] = []
    deselected: list[pytest.Item] = []
    for item in items:
        unit = _shard_unit(item, rootdir)
        (kept if assignment[unit] == shard_index else deselected).append(item)
    _order_shard_items(kept, rootdir)
    items[:] = kept
    if deselected:
        config.hook.pytest_deselected(items=deselected)


def _blocked_connect(*_args: object, **_kwargs: object) -> None:
    raise OSError(
        "network access is disabled in tests (tests/conftest.py:_no_network); "
        "use a fixture adapter or mock the client instead"
    )


def _blocked_connect_ex(*_args: object, **_kwargs: object) -> int:
    # connect_ex()'s contract is to return an errno instead of raising;
    # honor that contract rather than raising, so a caller that branches
    # on the return value (rather than catching an exception) still sees
    # network access refused.
    return errno.ECONNREFUSED


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block every socket connection attempt for the duration of each test.

    `socket.socket.connect`/`.connect_ex` are the choke points both
    `httpx` and `alpaca-py` (and anything else built on the stdlib socket
    layer) ultimately call through, so patching them here is sufficient
    without special-casing per-library transports. DuckDB's own extension
    auto-install/auto-load HTTP client bypasses this entirely (it isn't
    built on Python's socket module); `store.db.configure_connection`
    disables that separately.
    """
    monkeypatch.setattr(socket.socket, "connect", _blocked_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked_connect_ex)


_DUCKDB_CONNECT = duckdb.connect


def _single_threaded_connect(
    database: str | Path = ":memory:",
    read_only: bool = False,
    config: dict[str, Any] | None = None,
    **kwargs: Any,
) -> duckdb.DuckDBPyConnection:
    """`duckdb.connect` with `threads=1` unless the caller set `threads`."""
    return _DUCKDB_CONNECT(database, read_only, {"threads": 1, **(config or {})}, **kwargs)


@pytest.fixture(autouse=True, scope="session")
def _single_threaded_duckdb() -> Iterator[None]:
    """Open every DuckDB database in the test process with `threads=1` (#953).

    With the default (`threads` = CPU count), each database instance starts
    `threads - 1` native worker threads and joins them when its last
    connection closes. The tests open and close thousands of short-lived
    instances per xdist worker (every `open_for_write`/`open_read_only` is
    one), so that is tens of thousands of native thread exits. On Linux,
    DuckDB 1.5.5 allocates through its bundled jemalloc
    (5.3.0-196-ga25b9b8), whose thread-teardown path (`tsd_add_nominal`) can
    segfault. jemalloc fixed this in 5.4.0 (jemalloc#2981), and DuckDB does
    not ship that fix yet. On CI that killed a random xdist worker inside
    `conn.close()`, with no Python thread marked current in the dump. With
    `threads=1`, DuckDB starts no worker threads, so that teardown path
    never runs. Query results are unchanged; only DuckDB's intra-query
    parallelism goes. Production connections are untouched.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(duckdb, "connect", _single_threaded_connect)
        yield


def _check_no_real_env_file(when: str) -> None:
    current = os.environ.get("TRADEPARTNER_ENV_FILE")
    assert current == str(NO_ENV_FILE), (
        f"at session {when} TRADEPARTNER_ENV_FILE is {current!r}, not {str(NO_ENV_FILE)!r}: "
        "a test changed it without monkeypatch (tests/conftest.py:_no_real_env_file)"
    )
    assert not NO_ENV_FILE.exists(), (
        f"at session {when} {NO_ENV_FILE} exists; tests must never create it "
        "(tests/conftest.py:_no_real_env_file)"
    )


@pytest.fixture(autouse=True, scope="session")
def _no_real_env_file() -> Iterator[None]:
    """Fail the run if the `.env` guard is not in force at session start or end (#3623).

    The guard itself is the module-level `os.environ["TRADEPARTNER_ENV_FILE"]`
    assignment above. A test that needs an env file writes its own and names it
    with `monkeypatch.setenv`, which is undone before this fixture's final
    check; a plain `os.environ[...] =` or `del` leaks and fails here. This stops
    accidental loading through `Settings`; it does not stop a test that opens
    the file on purpose, nor hide variables already exported in the shell.
    """
    _check_no_real_env_file("start")
    yield
    _check_no_real_env_file("end")


@pytest.fixture(autouse=True)
def _no_shared_edgar_pace_file(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests never touch `~/.cache/tradepartner/edgar-rate.lock` (#3544): the
    shared cross-process pace file is off unless a test module sets
    `USES_SHARED_EDGAR_PACE = True` and passes its own tmp lock path."""
    if getattr(request.module, "USES_SHARED_EDGAR_PACE", False):
        return
    monkeypatch.setattr(edgar_raw, "_shared_lock_path", lambda _settings: None)


@pytest.fixture(autouse=True)
def _reset_edgar_rate_limit_block() -> None:
    """Start every test with `edgar_raw`'s process-wide block cleared (#761)
    and its limiter's stamp forgotten (#3039: a test that fakes
    `time.monotonic` leaves a stamp from its own clock behind)."""
    edgar_raw._RATE_LIMIT_BLOCK._waits_running = 0
    edgar_raw._RATE_LIMIT_BLOCK.clear()
    edgar_raw._LIMITER._last_request_monotonic = None


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """`Settings` with `store.path` pointed at a fresh tmp file and no
    `.env` loaded, so tests are isolated from both the real store and the
    real environment."""
    return Settings(_env_file=None, store={"path": str(tmp_path / "test_store.duckdb")})


def _table_column_types(conn: duckdb.DuckDBPyConnection, table: str) -> dict[str, str]:
    """`{column_name: duckdb_type_name}` for `table`, freshly queried (no
    caching here — unlike `store.db._column_types`, this runs once per
    fixture CSV, not once per row)."""
    rows = conn.execute(
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ?",
        [table],
    ).fetchall()
    return dict(rows)


def _not_null_varchar_columns(conn: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    """The `VARCHAR` columns of `table` that are `NOT NULL`.

    Passed as `read_csv`'s `force_not_null` so a CSV cell destined for one
    of these columns round-trips as an empty string rather than `NULL`
    (verified by hand: DuckDB's `read_csv` treats *both* an unquoted and a
    quoted-empty field as `NULL` by default, regardless of `all_varchar`,
    which would otherwise trip the column's `NOT NULL` constraint even
    though the schema itself uses `''` — never `NULL` — as its sentinel
    for e.g. `facts.class_member`'s undimensioned case; see
    `store/schema.py`'s comment on that column and issue #28).
    """
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = ? AND data_type = 'VARCHAR' AND is_nullable = 'NO'",
        [table],
    ).fetchall()
    return [row[0] for row in rows]


def _assert_header_matches_columns(
    csv_path: Path, table: str, column_types: dict[str, str]
) -> None:
    """Fail loudly if any CSV header cell is not an exact, case-sensitive
    match for one of `table`'s real column names.

    `INSERT ... BY NAME` binds SQL identifiers case-*insensitively*, so a
    typo'd or wrong-case header (e.g. `KNOWN_AT` for `known_at`) would
    otherwise bind silently instead of surfacing the mistake.
    """
    with csv_path.open(newline="") as fh:
        header = next(csv.reader(fh), [])
    unknown = [column for column in header if column not in column_types]
    if unknown:
        raise ValueError(
            f"{csv_path.name}: header column(s) {unknown!r} do not exactly match "
            f"(case-sensitive) any column of table {table!r}; known columns: "
            f"{sorted(column_types)}"
        )


def _assert_cell_formats(csv_path: Path, column_types: dict[str, str]) -> None:
    """Fail loudly if any cell destined for a `TIMESTAMPTZ` column lacks an
    explicit UTC offset/`Z` suffix, or any cell destined for a `DATE`
    column is not a bare `YYYY-MM-DD` (empty cells, i.e. NULL, are exempt
    from both)."""
    tz_columns = {name for name, kind in column_types.items() if kind == _TIMESTAMPTZ_TYPE}
    date_columns = {name for name, kind in column_types.items() if kind == _DATE_TYPE}
    if not tz_columns and not date_columns:
        return
    with csv_path.open(newline="") as fh:
        reader = csv.DictReader(fh)
        for line_no, record in enumerate(reader, start=2):  # header is line 1
            for column in tz_columns:
                value = record.get(column) or ""
                if value and not _TZ_OFFSET_PATTERN.search(value):
                    raise ValueError(
                        f"{csv_path.name}:{line_no} column {column!r} = {value!r} has "
                        "no explicit UTC offset or 'Z' suffix; DuckDB would silently "
                        "interpret it in the session TimeZone rather than reject it"
                    )
            for column in date_columns:
                value = record.get(column) or ""
                if value and not _BARE_DATE_PATTERN.fullmatch(value):
                    raise ValueError(
                        f"{csv_path.name}:{line_no} column {column!r} = {value!r} is not "
                        "a bare YYYY-MM-DD date; DuckDB would silently accept a "
                        "datetime-looking value on a DATE column too, discarding the "
                        "time-of-day"
                    )


def load_universe_fixtures(conn: duckdb.DuckDBPyConnection, fixtures_dir: Path) -> None:
    """Load every `<table>.csv` in `fixtures_dir` into the store table of
    the same name. A no-op if `fixtures_dir` does not exist.

    Columns bind **by CSV header name** (`INSERT ... BY NAME`), so a
    fixture's column order need not match the table's; every cell is read
    as text (`all_varchar=true`) and DuckDB casts it to the target
    column's real type on insert. Before that, every CSV header cell must
    exactly match a real column name (`_assert_header_matches_columns`),
    and every `TIMESTAMPTZ`/`DATE` cell must be in the expected format
    (`_assert_cell_formats`). Every `VARCHAR NOT NULL` column is passed to
    `read_csv`'s `force_not_null` (`_not_null_varchar_columns`) so an
    empty cell for one of those columns loads as `''`, matching the
    schema's own sentinel convention, instead of `NULL`.

    Then creates `store_markers` and writes the `fixture` marker row
    (strategy-lab spec, Definitions, Fixture marker; plan T101), the store's
    proof that it is a fixture store and not a copy of the real one. A missing
    `fixtures_dir` writes nothing, marker included.
    """
    if not fixtures_dir.is_dir():
        return
    lab_schema.create_store_markers(conn)
    lab_schema.write_fixture_marker(conn, "tests/conftest.py:load_universe_fixtures")
    _load_table_csvs(conn, fixtures_dir)


def load_chain_overlay(conn: duckdb.DuckDBPyConnection) -> None:
    """Load the successor-chain overlay (`tests/fixtures/universe/chains/`, #821,
    T187) on top of a store `load_universe_fixtures` filled: the four req 13 chain
    pairs' rows and their `successor_chains` rows, kept out of the universe every
    other test reads."""
    _load_table_csvs(conn, _FIXTURES_CHAINS_DIR)


def _load_table_csvs(conn: duckdb.DuckDBPyConnection, fixtures_dir: Path) -> None:
    """Insert every `<table>.csv` in `fixtures_dir`, checked as
    `load_universe_fixtures` documents."""
    for csv_path in sorted(fixtures_dir.glob("*.csv")):
        table = csv_path.stem
        if table not in schema.TABLE_NAMES:
            raise ValueError(
                f"fixture CSV {csv_path.name!r} does not match any store "
                f"table name (known tables: {schema.TABLE_NAMES})"
            )
        # Old-version fixtures omit tables introduced after their schema version.
        if table in ("spinoff_allocations", "delisting_reasons") and not _table_column_types(
            conn, table
        ):
            continue
        column_types = _table_column_types(conn, table)
        _assert_header_matches_columns(csv_path, table, column_types)
        _assert_cell_formats(csv_path, column_types)
        force_not_null = _not_null_varchar_columns(conn, table)
        conn.execute(
            f"INSERT INTO {table} BY NAME SELECT * FROM "
            "read_csv(?, header=true, all_varchar=true, force_not_null=?)",
            [str(csv_path), force_not_null],
        )


# Truncation-invariance tests walk ~1,900 probes in one test, 250 to 450 worker-seconds each,
# which set the shard wall clock (#1754, T216): xdist can only spread whole tests. So each such
# test is parametrised over `PROBE_CHUNKS` strided slices of its probe list (`probe_chunk`), run
# with the same assertions; a count-and-hash pin per test proves the slices are the old probe set.
# Odd, so a chunk's stride alternates parity: the gap test's stale key alternates by position
# (`i % 2`), and an even stride would give a chunk only one of its two keys.
PROBE_CHUNKS = 9


def probe_chunk_indices(count: int, chunk: int) -> range:
    """The positions of chunk `chunk` (of `PROBE_CHUNKS`) in a probe list of `count`, strided
    so every chunk spans the whole timeline and the chunks cost about the same."""
    return range(chunk, count, PROBE_CHUNKS)


def probe_chunk(probes: Sequence[datetime], chunk: int) -> list[datetime]:
    """Chunk `chunk` of `probes`: positions `chunk`, `chunk + PROBE_CHUNKS`, ..."""
    return [probes[i] for i in probe_chunk_indices(len(probes), chunk)]


def probe_digest(probes: Iterable[datetime]) -> str:
    """A SHA-256 over the sorted probes' ISO strings, so a test can pin a probe set."""
    return hashlib.sha256("\n".join(sorted(p.isoformat() for p in probes)).encode()).hexdigest()


def assert_chunks_are_the_probe_set(probes: Sequence[datetime], count: int, digest: str) -> None:
    """The chunks of `probes` are disjoint and their union is exactly the pinned probe set:
    `count` probes with SHA-256 `digest` (`probe_digest`). No probe dropped or doubled."""
    chunks = [probe_chunk(probes, c) for c in range(PROBE_CHUNKS)]
    union = [t for chunk in chunks for t in chunk]
    assert len(union) == len(set(union)) == count
    assert probe_digest(union) == digest
    assert sorted(union) == sorted(probes)


def failing_chunks(probes: Sequence[datetime], check: Callable[[datetime], None]) -> list[int]:
    """Which chunks of `probes` hold a probe `check` fails on (it raises AssertionError)."""
    failed: list[int] = []
    for chunk in range(PROBE_CHUNKS):
        try:
            for t in probe_chunk(probes, chunk):
                check(t)
        except AssertionError:
            failed.append(chunk)
    return failed


_ORIGINAL_LOAD_UNIVERSE_FIXTURES = load_universe_fixtures
_ORIGINAL_LOAD_CHAIN_OVERLAY = load_chain_overlay


def _store_builder_is_patched() -> bool:
    """Use a fresh build when a test changed schema or fixture loading first."""
    if (
        load_universe_fixtures is not _ORIGINAL_LOAD_UNIVERSE_FIXTURES
        or load_chain_overlay is not _ORIGINAL_LOAD_CHAIN_OVERLAY
    ):
        return True
    return (
        any(
            value is not _ORIGINAL_SCHEMA_ATTRIBUTES.get(name)
            for name, value in vars(schema).items()
            if name != "_ALLOW_MIGRATION"
        )
        or schema._ALLOW_MIGRATION is not True
    )


@pytest.fixture(scope="session")
def _template_store_path(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str], Path]:
    """Build each kind once, lazily, inside this worker's session directory."""
    directory = tmp_path_factory.mktemp("store-templates")
    paths: dict[str, Path] = {}

    def get(kind: str) -> Path:
        if kind not in ("plain", "chain"):
            raise ValueError(f"unknown template kind: {kind}")
        if kind not in paths:
            path = directory / f"{kind}.duckdb"
            conn = duckdb.connect(str(path))
            try:
                configure_connection(conn)
                schema.init_schema(conn)
                load_universe_fixtures(conn, _FIXTURES_UNIVERSE_DIR)
                if kind == "chain":
                    load_chain_overlay(conn)
            finally:
                conn.close()
            paths[kind] = path
        return paths[kind]

    return get


@pytest.fixture
def fixture_store(
    tmp_path: Path, _template_store_path: Callable[[str], Path]
) -> Iterator[duckdb.DuckDBPyConnection]:
    """A private copy of the worker template; close its connection on teardown.

    A test that patches schema or fixture loading first gets a fresh build.
    """
    if _store_builder_is_patched():
        conn = duckdb.connect(":memory:")
        configure_connection(conn)
        schema.init_schema(conn)
        load_universe_fixtures(conn, _FIXTURES_UNIVERSE_DIR)
    else:
        path = tmp_path / "fixture_store.duckdb"
        shutil.copyfile(_template_store_path("plain"), path)
        conn = duckdb.connect(str(path))
        configure_connection(conn)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def chain_fixture_store(
    tmp_path: Path, _template_store_path: Callable[[str], Path]
) -> Iterator[duckdb.DuckDBPyConnection]:
    """`fixture_store` plus the successor-chain overlay (`load_chain_overlay`;
    #821, T187): only the chain tests read the four pairs."""
    if _store_builder_is_patched():
        conn = duckdb.connect(":memory:")
        configure_connection(conn)
        schema.init_schema(conn)
        load_universe_fixtures(conn, _FIXTURES_UNIVERSE_DIR)
        load_chain_overlay(conn)
    else:
        path = tmp_path / "chain_fixture_store.duckdb"
        shutil.copyfile(_template_store_path("chain"), path)
        conn = duckdb.connect(str(path))
        configure_connection(conn)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def lab_store(
    fixture_store: duckdb.DuckDBPyConnection,
) -> duckdb.DuckDBPyConnection:
    """`fixture_store` with the strategy-lab tables applied
    (`lab_schema.apply_lab_schema`; plan T101, choice 2): the store every lab
    task builds and tests on until the lab migration (T113) lands them in
    `init_schema`. Carries the fixture marker like `fixture_store`."""
    lab_schema.apply_lab_schema(fixture_store)
    return fixture_store


def mark_pre_lab(conn: duckdb.DuckDBPyConnection, hypothesis_id: int) -> None:
    """Mark `hypothesis_id` pre-lab on a fixture store (spec, Definitions,
    Frozen-key defaults: "a fixture store ... gets its pre-lab twins from a test
    helper that inserts the marker row"). The only writer of
    `pre_lab_hypotheses` outside the lab migration (T113). Needs the lab tables
    (`lab_store`)."""
    lab_schema.require_lab(conn)
    conn.execute(
        "INSERT INTO pre_lab_hypotheses (hypothesis_id, marked_at) VALUES (?, ?)",
        [hypothesis_id, utc_now()],
    )


@pytest.fixture
def fixture_store_path(tmp_path: Path, _template_store_path: Callable[[str], Path]) -> Path:
    """A temp-file store with the schema applied and the fixture universe
    loaded, closed before it is returned, so a test can open its own write
    and read-only connections to it (backtest plan T39b; shared by
    `tests/backtest/` and `tests/oracle/`). The file is never
    `settings.store.path`, so trials on it may be synthetic."""
    path = tmp_path / "fixture_store.duckdb"
    if _store_builder_is_patched():
        conn = duckdb.connect(str(path))
        try:
            configure_connection(conn)
            schema.init_schema(conn)
            load_universe_fixtures(conn, _FIXTURES_UNIVERSE_DIR)
        finally:
            conn.close()
    else:
        shutil.copyfile(_template_store_path("plain"), path)
    return path


def version_4_store(path: Path) -> Path:
    """Write a store file at `path` shaped as `init_schema` left it at schema
    version 4 (fact and registry tables, no journal; Phase 4 plan T49) with
    the fixture universe loaded and one `schema_version` row, and return
    `path`. Built from the current fact and registry DDL, which version 5 left
    unchanged (pinned by hash in `tests/store/test_journal_schema.py`), and
    never through `init_schema`, which would migrate it. For journal code
    that must refuse, and fact or registry reads that must still work, on a
    store no write has touched since T49.

    Also includes `schema._STATEMENT_FACTS_TABLE_DDL` (version 9, #660):
    anachronistic for a true version-4 store, but `load_universe_fixtures`
    below loads every fixture CSV generically, `statement_facts.csv`
    included, so the table must exist for that call to succeed — the same
    simplification this function already makes for every other fact
    table's shape. `schema._FILING_EVENTS_TABLE_DDL` (version 21, #1358) is
    there for the same reason (`filing_events.csv`), as are
    `schema._RATES_TABLE_DDL` (version 23, #1498; `rates.csv`),
    `schema._BORROW_STATUS_TABLE_DDL` (version 24, #1506; `borrow_status.csv`)
    and `schema._migrate_filing_name` (version 26, #1597; the
    `filing_name` provenance `CHECK` the fixture listings and
    classifications rows may carry), and `schema._SUCCESSOR_CHAINS_TABLE_DDL`
    (version 30, #821, plan T187; `successor_chains.csv`) and `schema._MERGERS_TABLE_DDL`
    (version 35, #1762, plan T248c; `mergers.csv`)."""
    conn = duckdb.connect(str(path))
    try:
        configure_connection(conn)
        for ddl in (
            schema._TABLE_DDL
            + schema._REGISTRY_TABLE_DDL
            + schema._STATEMENT_FACTS_TABLE_DDL
            + schema._FILING_EVENTS_TABLE_DDL
            + schema._RATES_TABLE_DDL
            + schema._BORROW_STATUS_TABLE_DDL
            + schema._SYMBOL_CHANGES_TABLE_DDL
            + schema._OPENFIGI_TYPES_TABLE_DDL
            + schema._SUCCESSOR_CHAINS_TABLE_DDL
            + schema._MERGERS_TABLE_DDL
            + schema._SNAPSHOT_SIGHTINGS_TABLE_DDL
        ):
            conn.execute(ddl)
        schema._migrate_filing_name(conn)
        conn.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (4, TIMESTAMPTZ "
            "'2026-09-26 12:00:00+00')"
        )
        load_universe_fixtures(conn, _FIXTURES_UNIVERSE_DIR)
    finally:
        conn.close()
    return path


@pytest.fixture(autouse=True)
def _plenty_of_free_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ingest floor and health's low-disk warning (#2454) read the real disk
    through `diskfloor.free_bytes`; no test's outcome may depend on the machine's
    free space, so every test sees 1 TB free unless it replaces the seam."""
    from tradepartner import diskfloor

    monkeypatch.setattr(diskfloor, "free_bytes", lambda path: 1_000_000_000_000)


def open_paper_window(settings: Settings, started_at: datetime, *, window_id: int = 1) -> None:
    """Insert one open paper window (no stop) started at `started_at`; its
    first session is the XNYS session on or after that New York date."""
    from tradepartner.store.db import insert_row, open_for_write

    with open_for_write(settings) as conn:
        insert_row(
            conn,
            "paper_windows",
            {
                "window_id": window_id,
                "hypothesis_id": 1,
                "first_rebalance_session": started_at.date(),
                "account_id": "paper",
                "starting_cash": 100_000.0,
                "starting_equity": 100_000.0,
                "code_version": "test",
                "started_at": started_at,
                "frozen_json": "{}",
                "frozen_sha256": "0" * 64,
                "known_at": started_at,
                "ingested_at": started_at,
            },
        )


@pytest.fixture(scope="module")
def unbound_handles() -> Iterator[None]:
    """Skip the engine's handle binding (#3533) for a module that reruns one trial over
    other windows or params as scaffolding (lookahead truncations, delay runs). Module
    scope, so module-scoped fixtures that run the engine see it too. The refusals
    themselves are tested in `backtest/test_engine_handle_binding.py`."""
    from tradepartner.backtest import engine

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(engine, "_check_handle_binding", lambda *args, **kwargs: None)
        yield
