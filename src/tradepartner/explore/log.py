"""The append-only exploration log and the text report."""

from __future__ import annotations

import fcntl
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO

from tradepartner.config import ExploreConfig, JumpGuardConfig
from tradepartner.explore.engine import Result, Row
from tradepartner.explore.passrule import LookRule, Reading
from tradepartner.explore.spec import PRICE_VINTAGE_RULE, Question, QuestionError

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
        "same_date_t": r.same_date_t,
        "same_date_clusters": r.same_date_clusters,
        "era_diffs": list(r.era_diffs),
        # #3831: the same look's headline under the other delisting policy (one look, both)
        "other_policy": r.other_policy,
        "mean_event_other": r.mean_event_other,
        "median_event_other": r.median_event_other,
        "mean_comparison_other": r.mean_comparison_other,
        "median_comparison_other": r.median_comparison_other,
        "diff_other": r.diff_other,
        "t_other": r.t_other,
        "same_date_diff_other": r.same_date_diff_other,
        "same_date_t_other": r.same_date_t_other,
    }


@dataclass(frozen=True)
class Plan:
    """What `append_plan` hands back: the look's id and how many runs came before it."""

    look_id: str
    prior_runs: int
    looks_in_question: int = 1  # plan rows under this question_id, this one included
    followups_in_question: int = 0  # of those, the ones carrying `prompted_by`


def _locked_lines(fh: IO[str]) -> list[dict[str, object]]:
    fh.seek(0)
    return [json.loads(ln) for ln in fh.read().splitlines() if ln.strip()]


def _prior_result(rows: list[dict[str, object]], fingerprint: str) -> dict[str, object] | None:
    """The result row of an earlier look with this fingerprint, if one was answered."""
    ids = {
        r["look_id"] for r in rows if r.get("kind") == "plan" and r["fingerprint"] == fingerprint
    }
    for r in rows:
        if r.get("kind") == "result" and r["look_id"] in ids:
            return r
    return None


def _show_prior(r: dict[str, object]) -> str:
    heads = "; ".join(
        f"h{h['horizon']} n={h['events']} same-date t={h['same_date_t']}"
        for h in r["headline"]  # type: ignore[attr-defined]
    )
    return f"{r['look_id']} at {r['at']}: {outcome_word(r)}; {heads}"


def outcome_word(r: dict[str, object]) -> str:
    """How a result row reads: its label, or `passed=...` on a row from before the tiers."""
    return f"label={r['label']}" if "label" in r else f"passed={r['passed']}"


def append_plan(
    path: Path,
    *,
    now: datetime,
    text: str,
    file_hash: str,
    q: Question,
    cost_bp: float | None,
    rule: LookRule,
    cfg: ExploreConfig,
    jump_guard: JumpGuardConfig | None = None,
) -> Plan:
    """Refuse a duplicate look, else append its plan row (before any read).

    The check and the append share one file lock, so parallel runs cannot both slip in.
    Looks per question are counted (the Plan carries the counts), never capped.
    Raises `QuestionError` on a duplicate; nothing is written then.
    """
    q.require_registration()
    guard = None if jump_guard is None else jump_guard.model_dump(mode="json")
    fingerprint = q.fingerprint(cost_bp, cfg.delisting_failure_return, guard)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as fh:  # append: earlier lines are never rewritten
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            rows = _locked_lines(fh)
            if (prior := _prior_result(rows, fingerprint)) is not None:
                raise QuestionError(
                    "duplicate look: this spec was already answered; prior result: "
                    + _show_prior(prior)
                )
            plans = [r for r in rows if r.get("kind") == "plan"]
            mine = [r for r in plans if r["question_id"] == q.question_id]
            followups = sum(1 for r in mine if r.get("prompted_by")) + (1 if q.prompted_by else 0)
            look_id = f"look-{len(plans) + 1}"
            answered = sum(1 for r in rows if r.get("kind") == "result" or "kind" not in r)
            line = {
                "kind": "plan",
                "look_id": look_id,
                "at": now.isoformat(),
                "question_id": q.question_id,
                "name": q.name,
                "proposer": q.proposer,
                "prompted_by": q.prompted_by,
                "expected_sign": "+" if q.expected_sign == 1 else "-",
                "look_rule": rule.as_json(),
                "spec_text": text,
                "file_sha256": file_hash,
                "fingerprint": fingerprint,
                "parameters": {
                    **q.params(),
                    "cost_bp": cost_bp,
                    "delisting_failure_return": cfg.delisting_failure_return,
                    "price_vintage_rule": PRICE_VINTAGE_RULE,
                    **({"jump_guard": guard} if guard and guard.get("enabled") else {}),
                },
            }
            fh.write(json.dumps(line, sort_keys=True, allow_nan=True) + "\n")
            fh.flush()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    return Plan(look_id, answered, len(mine) + 1, followups)


def append_result(
    path: Path, *, now: datetime, plan: Plan, q: Question, result: Result, reading: Reading
) -> None:
    """Append the result row that answers `plan`; `label` is the code's reading (never
    pass or fail), with the interval behind it and the question's look counts."""
    line = {
        "kind": "result",
        "look_id": plan.look_id,
        "at": now.isoformat(),
        "name": q.name,
        "window": [None if d is None else d.isoformat() for d in result.window],
        "last_session": result.last_session.isoformat(),
        "holdout_start": None if result.holdout_start is None else result.holdout_start.isoformat(),
        "limit_notes": result.notes,
        "headline": [_headline(r) for r in result.rows],
        "label": reading.label,
        "intervals": reading.intervals,
        "looks_in_question": plan.looks_in_question,
        "followups_in_question": plan.followups_in_question,
    }
    with path.open("a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.write(json.dumps(line, sort_keys=True, allow_nan=True) + "\n")
            fh.flush()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _bp(x: float | None) -> str:
    return "n/a" if x is None or x != x else f"{x * 1e4:+.1f}bp"


def _vol(x: float | None) -> str:
    return "n/a" if x is None or x != x else f"{x:+.4f}"


def format_result(
    res: Result,
    *,
    prior_runs: int,
    cost_bp: float | None,
    look_id: str = "",
    reading: Reading | None = None,
    plan: Plan | None = None,
) -> str:
    """The table plus the always-printed caveats."""
    fmt = _vol if res.outcome == "vol_change" else _bp
    lines = [
        f"explore: {res.name}   outcome: {res.outcome}   window: {res.window[0]} .. {res.window[1]}"
    ]
    lines += res.notes
    if reading is not None:
        lines.append(f"{look_id}: {reading.label} (computed by code; not a pass or fail)")
    if plan is not None:
        lines.append(
            f"  looks under this question: {plan.looks_in_question} "
            f"({plan.followups_in_question} follow-ups); counted, never capped"
        )
    spans = {s["horizon"]: s for s in reading.intervals} if reading is not None else {}
    for r in res.rows:
        lines += [
            f"\nhorizon {r.horizon} sessions",
            f"  events {r.events}  distinct dates {r.dates}  independent (per-name, "
            f"non-overlapping) {r.independent}  date blocks {r.blocks}",
            f"  event: mean {fmt(r.mean_event)}  median {fmt(r.median_event)}",
        ]
        if r.other_policy is not None:
            other = (
                f"  under {r.other_policy}: mean {fmt(r.mean_event_other)}  median "
                f"{fmt(r.median_event_other)}"
            )
            if r.same_date_diff_other is not None and r.same_date_t_other is not None:
                tv = r.same_date_t_other
                t = "n/a" if tv != tv else f"{tv:.2f}"
                other += f"  same-date difference {fmt(r.same_date_diff_other)}  t {t}"
            lines.append(other)
        if r.comparison_n:
            lines.append(
                f"  comparison (n {r.comparison_n}): mean {fmt(r.mean_comparison)}  "
                f"median {fmt(r.median_comparison)}"
            )
            if r.other_policy is not None:
                other_cmp = (
                    f"  comparison under {r.other_policy}: mean "
                    f"{fmt(r.mean_comparison_other)}  median {fmt(r.median_comparison_other)}"
                )
                if r.diff_other is not None and r.t_other is not None:
                    t = "n/a" if r.t_other != r.t_other else f"{r.t_other:.2f}"
                    other_cmp += f"  difference {fmt(r.diff_other)}  t {t}"
                lines.append(other_cmp)
        if r.diff is not None:
            what = "difference" if r.comparison_n else "mean vs zero"
            lines.append(
                f"  {what} {fmt(r.diff)}  clustered SE {fmt(r.se)}  t {r.t:.2f}  "
                f"({r.clusters} blocks of {r.block} sessions)"
            )
        if (span := spans.get(r.horizon)) is not None and span["low"] is not None:
            lines.append(
                f"  {float(span['level']) * 100:.0f}% interval (cluster-robust) "  # type: ignore[arg-type]
                f"{fmt(span['low'])} .. {fmt(span['high'])}"  # type: ignore[arg-type]
                f"  (t({r.same_date_clusters - 1}), {r.same_date_clusters} clusters)"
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
        "  - Names are mapped to filers as of the read limit, not each event date; a "
        "common-only universe is classified as of each event's close. Events with no next "
        "bar are dropped. A delisted name's exit is valued by the delisting policy "
        "(affected events are counted above); a name whose bars stop with no delisting "
        "record keeps its last close. The failure shock is a long-side value: a negative mean "
        "is not a short edge.",
        f"  - Prior explore runs on record: {prior_runs}; this is run {prior_runs + 1}. "
        "Count them when you weigh a result.",
        "  - Entry next open, exit close after the horizon; events whose window passes the "
        "last readable session are dropped. Overlapping events are not independent.",
    ]
    return "\n".join(lines)
