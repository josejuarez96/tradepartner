"""`explore run` and `explore log` as plain functions (the CLI only wires them)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tradepartner.config import Settings
from tradepartner.discovery.records import (
    LookAlreadyRecorded,
    append_finding,
    finding_from_look,
    findings_path,
    verified_rows,
)
from tradepartner.explore import frame as frame_mod
from tradepartner.explore.engine import run_question
from tradepartner.explore.log import (
    append_plan,
    append_result,
    format_result,
    log_path,
    outcome_word,
    read_log,
)
from tradepartner.explore.passrule import LookRule, read_look
from tradepartner.explore.spec import parse_question
from tradepartner.store.db import open_read_only
from tradepartner.store.jump_guard import identity as jump_guard_identity


def run_file(path: Path, settings: Settings, now: datetime, cost_bp: float | None) -> str:
    """Plan, run and log one look; return the report.

    The plan row (full spec text, hashes, expected sign, pass rule, proposer, prompted_by)
    is on disk before the store is opened, so a run that raises still leaves its plan.
    A duplicate spec is refused before any plan row is written; nothing is refused for a
    weak result or a count of looks. The result row's `label` is computed by code from config.

    Raises `QuestionError` for a file or setting that cannot be run.
    """
    raw = path.read_bytes()
    q = parse_question(raw.decode("utf-8"))  # one read: the logged text is the parsed text
    file_hash = hashlib.sha256(raw).hexdigest()
    cfg = settings.explore
    rule = LookRule.from_config(cfg)
    log = log_path(settings.store.path)
    verified_rows(findings_path(settings.store.path))  # a broken register costs no look
    _backfill_findings(log, settings)
    plan = append_plan(
        log,
        now=now,
        text=raw.decode("utf-8"),
        file_hash=file_hash,
        q=q,
        cost_bp=cost_bp,
        rule=rule,
        cfg=cfg,
        jump_guard=jump_guard_identity(settings.jump_guard),
    )
    with open_read_only(settings) as conn:
        result = run_question(conn, settings, q, now, cost_bp, release=conn.close)
    reading = read_look(result.rows, rule)
    append_result(log, now=now, plan=plan, q=q, result=result, reading=reading)
    _backfill_findings(log, settings)
    return format_result(
        result,
        prior_runs=plan.prior_runs,
        cost_bp=cost_bp,
        look_id=plan.look_id,
        reading=reading,
        plan=plan,
    )


def frame_file(path: Path, settings: Settings, now: datetime) -> str:
    """Build the event frame of a question file and write it under `discovery/frames/`
    beside the store (never into the store); return the report.

    No plan or look row: a frame measures nothing about an effect, so it is not a look.
    Raises `QuestionError` for a file or setting that cannot be framed.
    """
    q = parse_question(path.read_bytes().decode("utf-8"))
    with open_read_only(settings) as conn:
        fr = frame_mod.build_frame(conn, settings, q, now, release=conn.close)
    target, written = frame_mod.write_frame(fr, frame_mod.frame_dir(settings.store.path))
    return frame_mod.format_report(fr, target, written)


def _backfill_findings(log: Path, settings: Settings) -> None:
    """Every answered look has exactly one finding row, pass or null (#3784 PR 2).

    Run after each result, and before each plan so a look whose finding write failed gets
    its row on the next run.
    """
    rows = read_log(log)
    path = findings_path(settings.store.path)
    have = {str(i) for r in verified_rows(path) if r["row"] == "finding" for i in r["look_ids"]}  # type: ignore[attr-defined]
    plans = {str(r["look_id"]): r for r in rows if r.get("kind") == "plan"}
    for res in rows:
        if res.get("kind") == "result" and str(res["look_id"]) not in have:
            try:
                append_finding(path, finding_from_look(plans[str(res["look_id"])], res, rows))
            except LookAlreadyRecorded:
                continue  # a run that overlapped this one wrote it first (checked under the lock)


def format_log(settings: Settings, now: datetime | None = None) -> str:
    """Every logged look, one line each, with a count.

    A plan with no result is `running` within `explore.running_grace_minutes` of its plan
    row and `abandoned (no result)` after that.
    """
    now = now or datetime.now(UTC)
    grace = timedelta(minutes=settings.explore.running_grace_minutes)
    entries = read_log(log_path(settings.store.path))
    results = {str(e["look_id"]): e for e in entries if e.get("kind") == "result"}
    plans = [e for e in entries if e.get("kind") == "plan"]
    legacy = [e for e in entries if "kind" not in e]
    out = [f"{len(results) + len(legacy)} explore run(s) on record ({len(plans)} planned)"]
    for e in legacy:  # runs logged before plan rows existed
        out.append(f"{e['at']}  {str(e['file_sha256'])[:10]}  {e['name']}  {_heads(e)}")
    for p in plans:
        r = results.get(str(p["look_id"]))
        if r is not None:
            tail = f"{outcome_word(r)}  {_heads(r)}"
        elif now - datetime.fromisoformat(str(p["at"])) <= grace:
            tail = "running (no result yet)"
        else:
            tail = "abandoned (no result: the run raised or was stopped)"
        out.append(f"{p['at']}  {p['look_id']}  {p['question_id']}  {p['name']}  {tail}")
    return "\n".join(out)


def _heads(e: dict[str, object]) -> str:
    return "; ".join(
        f"h{h['horizon']} n={h['events']} diff={h['diff']}"
        for h in e["headline"]  # type: ignore[attr-defined]
    )
