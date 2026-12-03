"""`explore run` and `explore log` as plain functions (the CLI only wires them)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from tradepartner.config import Settings
from tradepartner.explore.engine import run_question
from tradepartner.explore.log import append_log, format_result, log_path, read_log
from tradepartner.explore.spec import load_question
from tradepartner.store.db import open_read_only


def run_file(path: Path, settings: Settings, now: datetime, cost_bp: float | None) -> str:
    """Run the question file on one read-only connection, log the run, return the report.

    Raises `QuestionError` for a file or setting that cannot be run (nothing is logged
    then: only answered questions count as looking).
    """
    q, file_hash = load_question(path)
    with open_read_only(settings) as conn:
        result = run_question(conn, settings, q, now, cost_bp, release=conn.close)
    log = log_path(settings.store.path)
    prior = append_log(log, now=now, file_hash=file_hash, q=q, result=result, cost_bp=cost_bp)
    return format_result(result, prior_runs=prior, cost_bp=cost_bp)


def format_log(settings: Settings) -> str:
    """Every logged run, one line each, with a count."""
    entries = read_log(log_path(settings.store.path))
    out = [f"{len(entries)} explore run(s) on record"]
    for e in entries:
        heads = "; ".join(
            f"h{h['horizon']} n={h['events']} diff={h['diff']}"
            for h in e["headline"]  # type: ignore[attr-defined]
        )
        out.append(f"{e['at']}  {str(e['file_sha256'])[:10]}  {e['name']}  {heads}")
    return "\n".join(out)
