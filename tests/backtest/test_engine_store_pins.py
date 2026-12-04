"""Literal store run pins captured before bounding engine price reads (#3992)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import date
from pathlib import Path

import duckdb
import pytest

from backtest import test_engine
from tradepartner.backtest import results
from tradepartner.backtest.engine import run
from tradepartner.backtest.hypothesis import frozen_params_of
from tradepartner.backtest.schedule import read_time, rebalance_sessions
from tradepartner.backtest.store_provider import StoreProvider
from tradepartner.config import Settings
from tradepartner.store import registry

START, END = date(2019, 1, 2), date(2019, 6, 28)
LEVELS = (0.0, 15.0, 60.0)
MOMENTUM_RUN_DIGESTS = {
    0.0: "211334eb6ff612b0f42f06a36ded558c683e195c3ce3369562a8412f23d7f543",
    15.0: "dfbec595fae4216da3d750b978b93ec8bfa6179364f863228b1a08a00fd0456a",
    60.0: "cc136c557816131bed4ce6c3a1e6db342d6ccbffcbc32615eb39f6312923b37e",
}
MOMENTUM_METRICS_SHA256 = "92b8a7566cb5c63ad220ccfd6cbcb2471534e3159c007b4f34095efe27590b87"
LONG_SHORT_RUN_DIGESTS = {
    0.0: "f99723c7534d3a7d3c3be18f07e971f58a0dfcdff135bdf495685d4e3419b551",
    15.0: "0b365b8a6c72dc9cbcf44ef3e91c90f5a4af1b37e995c3ec2327c911abffa9ff",
    60.0: "073346e5e12c4a32b3243ecfeff829bc7508415c4d21f1f4c3eaa3d191de142b",
}
LONG_SHORT_METRICS_SHA256 = "075f54ba2311fdf8a775c3225a1abfe2c810ed5376850f6147cec89a4d7c86a0"


def _run(fixture_store_path: Path, *, side: str) -> tuple[dict[float, str], str]:
    portfolio: dict[str, object] = {}
    if side == "long_short":
        portfolio = {"side": "long_short", "gross_exposure": 1.0, "net_exposure": 0.0}
    settings = Settings(
        _env_file=None,
        store={"path": str(fixture_store_path.with_name("real_store.duckdb"))},
        strategy={"top_fraction": 0.5},
        costs={"per_side_bps": 15.0, "sensitivity_per_side_bps": [0.0, 60.0]},
        portfolio=portfolio,
        schedule={"rebalance_cadence": "month_end"},
        holdout={"start": date(2023, 1, 1), "end": date(2025, 12, 31)},
        metrics={"risk_free_source": "constant"},
    )
    conn = duckdb.connect(str(fixture_store_path))
    try:
        hypothesis = registry.register_hypothesis(
            conn,
            slug=f"pin-{side}",
            family="momentum",
            title=f"store pin {side}",
            doc_path=f"docs/hypotheses/pin-{side}.md",
            doc_sha256="0" * 64,
            params=frozen_params_of(settings, family="momentum"),
            in_sample_start=START,
            holdout_start=date(2023, 1, 1),
            holdout_end=date(2025, 12, 31),
            registered_by="test",
            settings=settings,
        )
        sessions = rebalance_sessions(START, END, "month_end")
        handle = registry.open_trial(
            conn,
            hypothesis_id=hypothesis.hypothesis_id,
            kind="in_sample",
            start_session=START,
            end_session=END,
            data_cutoff=read_time(sessions[-1], "month_end"),
            synthetic=True,
            run_by="test",
            settings=settings,
        )
        connect = test_engine._lend(conn)
        with StoreProvider(connect, handle, settings, registry_connect=connect) as provider:
            runs = run(settings, provider, START, END, handle, LEVELS, family="momentum")
        digests = {level: test_engine._run_digest(result) for level, result in runs.items()}
        metric_rows = results.metric_rows(runs, settings, cadence="month_end", family="momentum")
        payload = [test_engine._rounded(dataclasses.asdict(row)) for row in metric_rows]
        metric_digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        print(f"{side}: runs={digests!r} metrics={metric_digest}")
        return digests, metric_digest
    finally:
        conn.close()


@pytest.mark.usefixtures("_no_real_env_file")
def test_month_end_momentum_store_run_is_pinned(fixture_store_path: Path) -> None:
    digests, metrics = _run(fixture_store_path, side="long_only")
    assert digests == MOMENTUM_RUN_DIGESTS
    assert metrics == MOMENTUM_METRICS_SHA256


@pytest.mark.usefixtures("_no_real_env_file")
def test_long_short_store_run_is_pinned(fixture_store_path: Path) -> None:
    digests, metrics = _run(fixture_store_path, side="long_short")
    assert digests == LONG_SHORT_RUN_DIGESTS
    assert metrics == LONG_SHORT_METRICS_SHA256
