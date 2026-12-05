"""The data-processing v2 resource budget, measured (DP3, #4035; spec P3).

On main this RECORDS today's `--rebuild-index` final pass over a synthetic store at 1x
and 4x CIKs (`tests/bench/synthetic_store.py`): per-phase peak RSS, connection holds,
temp bytes and wall time, each in its own process so `ru_maxrss` is that pass's alone.
The memory-ratio check (P3: peak RSS at 4x <= 1.15 x peak RSS at 1x) is `xfail` until
DP6 makes the pass follow the batch, not the store; DP6 removes the mark.

Size: `TP_BENCH_CIKS` is the 1x CIK count (default 120; 4x is four times it). The spec's
1x is 1,000 and the budget is 6 minutes, so the size is shrunk with 4:1 kept: CI measured
1x = 400 (4x = 1,600) at 898 s on one shard, about 0.45 s per CIK over both runs. Set it
small for a local run, for example `TP_BENCH_CIKS=25`. `TP_BENCH_REPORT` names a file the
measured numbers are written to as JSON. The measured pass runs once per session: under
xdist the first worker takes a file lock and the rest read its result.

Marked `slow` (#3647): `-m "not slow"` leaves it out. CI selects it by `ci_scope` when a
PR touches a module this file imports, and the full suite on every push to main.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from filelock import FileLock
from synthetic_store import Spec, digest, generate

from tradepartner.progress import ResourceProbe, parse_fields

pytestmark = pytest.mark.slow

HERE = Path(__file__).resolve().parent
BASE_CIKS = int(os.environ.get("TP_BENCH_CIKS", "120"))
#: Spec P3: memory follows the batch, not the store.
MAX_RSS_RATIO = 1.15


def _measure(root: Path, ciks: int) -> dict[str, Any]:
    """Generate `ciks` issuers under `root`, then run the seed in a fresh process."""
    started = time.monotonic()
    counts = generate(Spec(ciks=ciks), root)
    generated = time.monotonic() - started
    run = subprocess.run(
        [
            sys.executable,
            str(HERE / "synthetic_store.py"),
            "run",
            "--root",
            str(root),
            "--ciks",
            str(ciks),
        ],
        capture_output=True,
        text=True,
        timeout=1800,
    )
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
    result = json.loads(run.stdout.strip().splitlines()[-1])
    result.update(counts, generate_seconds=round(generated, 2))
    return result


@pytest.fixture(scope="session")
def measured(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, Any]]:
    """The 1x and 4x results, measured once per session across xdist workers."""
    shared = tmp_path_factory.getbasetemp().parent / "dp3-processing-budget"
    shared.mkdir(exist_ok=True)
    with FileLock(str(shared / "lock")):
        cache = shared / f"result-{BASE_CIKS}.json"
        if cache.is_file():
            return json.loads(cache.read_text())  # type: ignore[no-any-return]
        out = {
            label: _measure(shared / label, size)
            for label, size in (("1x", BASE_CIKS), ("4x", 4 * BASE_CIKS))
        }
        cache.write_text(json.dumps(out))
    report = os.environ.get("TP_BENCH_REPORT")
    if report:
        Path(report).write_text(json.dumps(out, indent=2))
    print("\nDP3 final-pass benchmark:", json.dumps(out, indent=2))
    return out


# --- the generator -----------------------------------------------------------------


def test_the_generator_is_deterministic(tmp_path: Path) -> None:
    spec = Spec(ciks=30)
    first = generate(spec, tmp_path / "a")
    again = generate(spec, tmp_path / "b")
    assert first == again
    assert digest(tmp_path / "a") == digest(tmp_path / "b")
    generate(Spec(ciks=30, seed=8), tmp_path / "c")
    assert digest(tmp_path / "c") != digest(tmp_path / "a")


def test_the_generator_makes_the_specified_shape(tmp_path: Path) -> None:
    spec = Spec(ciks=40)
    counts = generate(spec, tmp_path)
    pairs = 2  # CIKs 0 and 20 each share one accession with the next CIK
    assert counts["filings"] == 40 * spec.filings_per_cik + 2 * pairs
    assert counts["facts"] == 40 * spec.facts_per_cik
    assert counts["index_lines"] == counts["filings"]


def test_sizes_scale_without_changing_a_shared_cik(tmp_path: Path) -> None:
    """The 1x store is the first quarter of the 4x store: a CIK's bytes depend on its index only."""
    from synthetic_store import facts_of, filings_of

    small, large = Spec(ciks=10), Spec(ciks=40)
    assert filings_of(small, 7) == filings_of(large, 7)
    assert facts_of(small, 7, filings_of(small, 7)) == facts_of(large, 7, filings_of(large, 7))


# --- the probes --------------------------------------------------------------------


def test_probe_marks_phases_holds_and_temp_bytes(tmp_path: Path) -> None:
    temp = tmp_path / "spill"
    temp.mkdir()
    ticks = iter(range(100))
    rss = iter([100, 150, 150, 400])
    probe = ResourceProbe([temp], clock=lambda: float(next(ticks)), rss=lambda: next(rss))
    probe.mark("a")
    (temp / "x.tmp").write_bytes(b"0" * 4096)
    with probe.hold("write"):
        pass
    probe.mark("b")
    probe.finish()
    a, b = probe.phases
    assert (a.name, a.peak_rss_bytes, a.rss_growth_bytes, a.temp_bytes_max) == ("a", 150, 50, 4096)
    assert b.peak_rss_bytes == 150 and b.rss_growth_bytes == 0
    assert probe.holds["write"].count == 1 and probe.holds["write"].max_seconds == 1.0
    assert probe.temp_bytes_max == 4096


def test_probe_fields_round_trip_through_a_run_message(tmp_path: Path) -> None:
    probe = ResourceProbe([tmp_path / "missing"], rss=lambda: 123456)
    probe.record_hold("write", 2.5)
    probe.record_hold("read", 0.25)
    fields = parse_fields(f"rule_fingerprint: abc; {probe.fields()}; index seed complete")
    assert fields == {
        "peak_rss_bytes": 123456.0,
        "write_hold_max_s": 2.5,
        "read_hold_max_s": 0.25,
        "temp_bytes": 0.0,
    }


def test_probe_overhead_is_negligible(tmp_path: Path) -> None:
    probe = ResourceProbe([tmp_path])
    started = time.perf_counter()
    for _ in range(2000):
        with probe.hold("read"):
            pass
    assert (time.perf_counter() - started) / 2000 < 0.005


# --- the benchmark -----------------------------------------------------------------


def test_the_final_pass_is_recorded_at_1x_and_4x(measured: dict[str, dict[str, Any]]) -> None:
    for label, size in (("1x", BASE_CIKS), ("4x", 4 * BASE_CIKS)):
        result = measured[label]
        assert result["ciks"] == size
        assert result["final_peak_rss_bytes"] > 0 and result["final_seconds"] > 0
        assert {p["phase"] for p in result["phases"]} >= {"prepare final", "final publish"}
    cph = {
        label: measured[label]["ciks"] / (measured[label]["final_seconds"] / 3600)
        for label in measured
    }
    print(f"final-pass CIKs per hour: {cph}")


def test_the_probes_wrote_their_fields_on_a_run_row(measured: dict[str, dict[str, Any]]) -> None:
    for label in ("1x", "4x"):
        fields = parse_fields(measured[label]["fields"])
        assert fields["peak_rss_bytes"] > 0
        assert fields["write_hold_max_s"] > 0  # the final pass writes under one lock
        assert {"read_hold_max_s", "temp_bytes"} <= fields.keys()
        stored = parse_fields(measured[label]["run_row_message"])
        assert stored == fields


@pytest.mark.xfail(
    reason="today's final pass keeps every CIK's answers and facts in memory (#4028): P3 holds "
    "after DP6's batches; DP6 removes this mark",
    strict=False,
)
def test_peak_rss_at_4x_is_within_the_p3_ratio_of_1x(measured: dict[str, dict[str, Any]]) -> None:
    one, four = measured["1x"]["final_peak_rss_bytes"], measured["4x"]["final_peak_rss_bytes"]
    print(f"peak RSS 1x {one}, 4x {four}, ratio {four / one:.3f}")
    assert four <= MAX_RSS_RATIO * one
