"""The append-only exploration log and the text report."""

from __future__ import annotations

import fcntl
import json
from datetime import datetime
from pathlib import Path

from tradepartner.explore.engine import Result, Row
from tradepartner.explore.spec import Question

LOG_NAME = "exploration_log.jsonl"


def log_path(store_path: str | Path) -> Path:
    """The log lives in the store's data folder, beside (never inside) the store file."""
    return Path(store_path).parent / LOG_NAME


def read_log(path: Path) -> list[dict[str, object]]:
    """Every logged run, oldest first; `[]` if there is no log yet."""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _headline(r: Row) -> dict[str, object]:
    return {
        "horizon": r.horizon,
        "events": r.events,
        "independent": r.independent,
        "mean_event": r.mean_event,
        "mean_comparison": r.mean_comparison,
        "diff": r.diff,
        "t": r.t,
        "same_date_diff": r.same_date_diff,
    }


def append_log(
    path: Path, *, now: datetime, file_hash: str, q: Question, result: Result, cost_bp: float | None
) -> int:
    """Append one line for this run and return how many runs the log held before it."""
    line = {
        "at": now.isoformat(),
        "file_sha256": file_hash,
        "name": q.name,
        "parameters": {**q.params(), "cost_bp": cost_bp},
        "window": [None if d is None else d.isoformat() for d in result.window],
        "last_session": result.last_session.isoformat(),
        "holdout_start": None if result.holdout_start is None else result.holdout_start.isoformat(),
        "limit_notes": result.notes,
        "headline": [_headline(r) for r in result.rows],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    # one lock around count-and-append, so parallel runs never share a run number
    with path.open("a+", encoding="utf-8") as fh:  # append: earlier lines are never rewritten
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.seek(0)
            prior = sum(1 for ln in fh.read().splitlines() if ln.strip())
            fh.write(json.dumps(line, sort_keys=True, allow_nan=True) + "\n")
            fh.flush()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    return prior


def _bp(x: float | None) -> str:
    return "n/a" if x is None or x != x else f"{x * 1e4:+.1f}bp"


def _vol(x: float | None) -> str:
    return "n/a" if x is None or x != x else f"{x:+.4f}"


def format_result(res: Result, *, prior_runs: int, cost_bp: float | None) -> str:
    """The table plus the always-printed caveats."""
    fmt = _vol if res.outcome == "vol_change" else _bp
    lines = [
        f"explore: {res.name}   outcome: {res.outcome}   window: {res.window[0]} .. {res.window[1]}"
    ]
    lines += res.notes
    for r in res.rows:
        lines += [
            f"\nhorizon {r.horizon} sessions",
            f"  events {r.events}  distinct dates {r.dates}  independent (per-name, "
            f"non-overlapping) {r.independent}  date blocks {r.blocks}",
            f"  event: mean {fmt(r.mean_event)}  median {fmt(r.median_event)}",
        ]
        if r.comparison_n:
            lines.append(
                f"  comparison (n {r.comparison_n}): mean {fmt(r.mean_comparison)}  "
                f"median {fmt(r.median_comparison)}"
            )
        if r.diff is not None:
            what = "difference" if r.comparison_n else "mean vs zero"
            lines.append(
                f"  {what} {fmt(r.diff)}  clustered SE {fmt(r.se)}  t {r.t:.2f}  "
                f"({r.clusters} blocks of {r.block} sessions)"
            )
        if r.same_date_diff is not None:
            lines.append(
                f"  same-date difference {fmt(r.same_date_diff)}  t {r.same_date_t:.2f}  "
                f"({r.same_date_dates} dates)"
            )
    costs = (
        f"a round-trip cost of {cost_bp:g}bp is deducted from every return"
        if cost_bp is not None
        else "no trading costs are deducted (use --cost-bp)"
    )
    lines += [
        "\nCAVEATS (always printed)",
        "  - Exploratory: not a registered trial, not evidence of an edge. Looking at many "
        "questions finds some by chance.",
        f"  - {costs}; it applies to events and comparison alike, so the difference is "
        "unchanged by it.",
        "  - Names are classified and mapped to filers as of the read limit, not each event "
        "date; events with no next bar are dropped and a name whose bars stop keeps its "
        "last close (no delisting return).",
        f"  - Prior explore runs on record: {prior_runs}; this is run {prior_runs + 1}. "
        "Count them when you weigh a result.",
        "  - Entry next open, exit close after the horizon; events whose window passes the "
        "last readable session are dropped. Overlapping events are not independent.",
    ]
    return "\n".join(lines)
