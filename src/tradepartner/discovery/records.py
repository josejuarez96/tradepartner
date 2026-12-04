"""The findings register (#3784 PR 2): `<store folder>/discovery/findings.jsonl`.

Append-only and hash-chained with the helpers of `picks/record.py` (each row hashes the one
before it, so an edit or reorder shows on the next read). Row types:

- `finding`: one per look result, pass or null, written by code (`finding_from_look`), or
  one per outside campaign (`record_campaign`: aggregates, a folder path, a LOOKLOG hash).
- `status`: promote, retire, suspect, superseded_by or rechecked_by.
- `metadata`: annotations for an older finding, without rewriting it.
- `data_flaw`: an input lineage flaw affecting every dependent finding.

**Status is derived, never a flag** (the pattern of `picks/guard.py`): a null finding is
`null`, an effect or information-value finding `lead`; `promote` makes it `screen`,
`retire` makes it `retired`. A `suspect` row, or a `data_flaw` row naming one of the
finding's `inputs` (at any time: a flaw is not a repair, #3899), makes it `suspect`; a
`superseded_by` / `rechecked_by` row makes it `superseded`, which is final, so a recheck
is what clears a suspect. Appends refuse when the chain does not verify. A finding row
holds aggregates only, never event rows.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

from tradepartner.config import DISCOVERY_DOMAINS, DISCOVERY_METHODS, DISCOVERY_VALUE_DIMENSIONS
from tradepartner.explore.passrule import PromotionRule, check_promotion
from tradepartner.picks.record import RecordError, _digest, _rows

__all__ = [
    "FINDINGS",
    "AlreadyAnnotated",
    "AlreadySuperseded",
    "LookAlreadyRecorded",
    "RecordError",
    "append",
    "append_data_flaw",
    "append_finding",
    "append_metadata",
    "append_status",
    "derive_status",
    "finding_from_look",
    "findings_path",
    "format_findings",
    "metadata_for",
    "record_campaign",
    "replacement_of",
    "verified_rows",
]

FINDINGS = "findings.jsonl"
KINDS = ("effect", "information_value", "null")
TARGETS = ("return", "risk", "business")
ENGINES = ("explore", "campaign")
_OUTCOME_TARGET = {
    "forward_return": "return",
    "excess_spy": "return",
    "excess_comparison": "return",
    "vol_change": "risk",
}


class LookAlreadyRecorded(RecordError):
    """A look already has its finding (another run wrote it first)."""


class AlreadyAnnotated(RecordError):
    """A `once` metadata append found the finding already annotated (checked under the lock)."""


class AlreadySuperseded(RecordError):
    """The finding already has a superseded_by or rechecked_by row (checked under the lock)."""


def findings_path(store_path: str | Path) -> Path:
    """The register lives in `discovery/` beside the store file, never inside the store."""
    return Path(store_path).parent / "discovery" / FINDINGS


def target_kind(outcome: str) -> str:
    """Which kind of target a look passed or failed on: return, risk or business.

    A business outcome (read from `facts`, amendment 1) is named `business_<what>`.
    """
    if outcome in _OUTCOME_TARGET:
        return _OUTCOME_TARGET[outcome]
    if outcome.startswith("business_"):
        return "business"
    raise RecordError(f"unknown outcome {outcome!r}: no target kind")


def _body(row: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in row.items() if k not in ("prev", "hash")}


def verified_rows(path: Path) -> list[dict[str, object]]:
    """Every row in order, after checking the hash chain; `RecordError` if it is broken."""
    prev = ""
    rows = _rows(path)
    for i, row in enumerate(rows):
        if row.get("prev") != prev or row.get("hash") != _digest(prev, _body(row)):
            raise RecordError(f"findings chain broken at row {i + 1} (edited or reordered)")
        prev = str(row["hash"])
    return rows


def _clean(x: object) -> object:
    """NaN and infinities become None so a row is plain JSON."""
    if isinstance(x, float) and not math.isfinite(x):
        return None
    if isinstance(x, list | tuple):
        return [_clean(v) for v in x]
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    return x


def append(
    path: Path,
    body: dict[str, object],
    check: Callable[[list[dict[str, object]]], None] | None = None,
) -> dict[str, object]:
    """Verify the chain, run `check` on the rows, then append `body`, all under one lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            rows = verified_rows(path)
            if check is not None:
                check(rows)
            prev = str(rows[-1]["hash"]) if rows else ""
            if fh.tell() > 0:  # a final row that lost its newline must not fuse with ours
                fh.seek(fh.tell() - 1)
                if fh.read(1) != "\n":
                    fh.write("\n")
            if body.get("row") == "finding":
                body = {**body, "id": f"f-{sum(1 for r in rows if r['row'] == 'finding') + 1}"}
            row = {**body, "prev": prev, "hash": _digest(prev, body)}
            fh.write(json.dumps(row, sort_keys=True) + "\n")
            fh.flush()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    return row


def _utc(now: datetime) -> str:
    if now.tzinfo is None or now.utcoffset() is None:
        raise RecordError("known_at must be tz-aware")
    return now.astimezone(UTC).isoformat()


def append_finding(path: Path, row: dict[str, object]) -> dict[str, object]:
    """Append one finding. A look gets exactly one: a second row for a `look_id` is refused.

    Returns the stored row (with its `id`). Raises `RecordError` on a broken chain.
    """
    if row["kind"] not in KINDS or row["target"] not in TARGETS or row["engine"] not in ENGINES:
        raise RecordError("a finding needs a known kind, target and engine")
    _validate_metadata(row)
    data_use = str(row.get("data_use", "own"))
    if data_use != "own" and not re.fullmatch(r"research_only:[A-Za-z0-9_.-]+", data_use):
        raise RecordError("data_use must be own or research_only:<vendor>")

    def one_per_look(rows: list[dict[str, object]]) -> None:
        done = {str(i) for r in rows if r["row"] == "finding" for i in r["look_ids"]}  # type: ignore[attr-defined]
        again = [i for i in row["look_ids"] if i in done]  # type: ignore[attr-defined]
        if again:
            raise LookAlreadyRecorded(f"look {again[0]} already has a finding")

    return append(path, {"row": "finding", **_clean(row), "data_use": data_use}, one_per_look)  # type: ignore[dict-item]


def derive_status(rows: list[dict[str, object]], finding_id: str) -> str:
    """null, lead, screen, retired, suspect or superseded, from the rows alone.

    Rows apply in register order (the latest wins), except that `superseded` is final and
    a retire or promote cannot clear `suspect`. A `data_flaw` on any input the finding
    ever declared marks it suspect, whenever the finding was recorded: a recorded flaw is
    not a repair (#3899), so a recheck must read a corrected input, not the flawed one.
    """
    found = [r for r in rows if r["row"] == "finding" and r["id"] == finding_id]
    if not found:
        raise RecordError(f"no finding {finding_id}")
    status = "null" if found[0]["kind"] == "null" else "lead"
    inputs = declared_inputs(rows, finding_id)
    for r in rows:
        # no time order: recording a flaw is not repairing the data, so a finding made
        # after it on the same column is suspect too, until a repair row exists (#3899)
        if r["row"] == "data_flaw" and r.get("input") in inputs and status != "superseded":
            status = "suspect"
        if r["row"] != "status" or r.get("finding_id") != finding_id:
            continue
        event = r["event"]
        if event in ("superseded_by", "rechecked_by"):
            status = "superseded"
        elif event == "suspect" and status != "superseded":
            status = "suspect"
        elif event == "retire" and status not in ("suspect", "superseded"):
            status = "retired"
        elif event == "promote" and status == "lead":
            status = "screen"
    return status


def _validate_metadata(row: dict[str, object]) -> None:
    topics = row.get("topics", [])
    if not isinstance(topics, list) or any(
        t not in sum(DISCOVERY_DOMAINS.values(), ()) for t in topics
    ):
        raise RecordError("unknown discovery topic")
    if row.get("method") is not None and row["method"] not in DISCOVERY_METHODS:
        raise RecordError("unknown discovery method")
    inputs = row.get("inputs", [])
    if not isinstance(inputs, list) or any(
        not isinstance(i, str) or len(i.split(".")) != 3 or not all(i.split(".")) for i in inputs
    ):
        raise RecordError("inputs must be source.table.column")
    values = row.get("value", {})
    if not isinstance(values, dict) or any(
        k not in DISCOVERY_VALUE_DIMENSIONS or v not in ("established", "failed", "untested")
        for k, v in values.items()
    ):
        raise RecordError("invalid discovery value dimension")
    if row.get("market_state") is not None and not row.get("market_state_known_at"):
        raise RecordError("market_state needs a point-in-time known_at")
    if row.get("market_state_known_at"):
        try:
            state_at = datetime.fromisoformat(str(row["market_state_known_at"]))
            finding_at = (
                datetime.fromisoformat(str(row["known_at"])) if row.get("known_at") else None
            )
        except ValueError:
            raise RecordError("invalid market state known_at") from None
        if state_at.tzinfo is None or state_at.utcoffset() is None:
            raise RecordError("market state known_at must be tz-aware")
        if finding_at is not None and state_at > finding_at:
            raise RecordError("market state cannot be known after the finding")
    informs = row.get("informs", [])
    if not isinstance(informs, list) or any(
        not isinstance(i, str) or not i.startswith(("f-", "q-")) for i in informs
    ):
        raise RecordError("informs must name finding or open-question ids")
    explanations = row.get("explanations", [])
    if not isinstance(explanations, list) or any(
        not isinstance(e, dict)
        or not e.get("distinguishing_test")
        or e.get("status", "untested") not in ("untested", "supported", "ruled out")
        for e in explanations
    ):
        raise RecordError("each explanation needs a distinguishing test and status")


def declared_inputs(rows: list[dict[str, object]], finding_id: str) -> set[str]:
    """Every input the finding ever declared (its row and all its metadata rows).

    A union, so a later metadata row that drops an input cannot clear a data flaw: only a
    recheck clears suspect.
    """
    out: set[str] = set()
    for r in rows:
        if r.get("row") == "finding" and r.get("id") == finding_id:
            raw = r.get("inputs", [])
        elif r.get("row") == "metadata" and r.get("finding_id") == finding_id:
            fields = r.get("fields")
            raw = fields.get("inputs", []) if isinstance(fields, dict) else []
        else:
            continue
        if isinstance(raw, list):
            out.update(str(x) for x in raw)
    return out


def metadata_for(rows: list[dict[str, object]], finding_id: str) -> dict[str, object]:
    """Latest append-only metadata overlay for one finding."""
    found = next((r for r in rows if r.get("row") == "finding" and r.get("id") == finding_id), None)
    if found is None:
        raise RecordError(f"no finding {finding_id}")
    result = dict(found)
    for row in rows:
        if row.get("row") == "metadata" and row.get("finding_id") == finding_id:
            fields = row["fields"]
            if isinstance(fields, dict):
                result.update(fields)
    return result


def append_metadata(
    path: Path,
    finding_id: str,
    fields: dict[str, object],
    known_at: datetime,
    *,
    once: bool = False,
) -> dict[str, object]:
    """Append metadata for a historical finding without changing its hash.

    With `once`, a finding that already has a metadata row is refused with
    `AlreadyAnnotated`, tested under the append's lock so two backfills cannot both write.
    """
    allowed = {
        "topics",
        "informs",
        "method",
        "inputs",
        "population",
        "market_state",
        "market_state_known_at",
        "value",
        "explanatory_note",
        "explanations",
        "strength",
        "uncertain",
    }
    if not fields or set(fields) - allowed:
        raise RecordError("metadata may update discovery annotations only")
    _validate_metadata({**fields, "known_at": _utc(known_at)})

    def check(rows: list[dict[str, object]]) -> None:
        found = metadata_for(rows, finding_id)
        if fields.get("market_state_known_at") and datetime.fromisoformat(
            str(fields["market_state_known_at"])
        ) > datetime.fromisoformat(str(found["known_at"])):
            # a market state must be known by the finding's own time, not the backfill's
            raise RecordError("market state cannot be known after the finding")
        if once and any(
            r.get("row") == "metadata" and r.get("finding_id") == finding_id for r in rows
        ):
            raise AlreadyAnnotated(f"{finding_id} already has metadata")

    return append(
        path,
        {"row": "metadata", "finding_id": finding_id, "fields": fields, "known_at": _utc(known_at)},
        check,
    )


def append_data_flaw(
    path: Path, input_name: str, reason: str, known_at: datetime
) -> dict[str, object]:
    """Flag every finding that used a flawed source.table.column."""
    _validate_metadata({"inputs": [input_name]})
    if not reason.strip():
        raise RecordError("data flaw needs a reason")
    return append(
        path,
        {"row": "data_flaw", "input": input_name, "reason": reason, "known_at": _utc(known_at)},
    )


def replacement_of(rows: list[dict[str, object]], finding_id: str) -> str | None:
    """The finding that superseded or rechecked `finding_id`, if any."""
    for r in rows:
        if (
            r.get("row") == "status"
            and r.get("finding_id") == finding_id
            and r.get("event") in ("superseded_by", "rechecked_by")
        ):
            return str(r["replacement"])
    return None


def append_status(
    path: Path,
    finding_id: str,
    event: str,
    reason: str,
    known_at: datetime,
    promotion: PromotionRule | None = None,
    replacement: str | None = None,
) -> dict[str, object]:
    """Append a status event; an invalid move is refused.

    `promote` (lead to screen) and `retire` as before. `suspect` flags one finding;
    `superseded_by` / `rechecked_by` name a later, current `replacement` finding and are
    final (a second one is refused with `AlreadySuperseded`).

    A `promote` needs the `promotion` rule (from config) and the finding must clear it
    (`check_promotion`: same-date |t| and independent events at every horizon, the same
    sign in a majority of eras); it is the only bar on the way to a paper screen.
    """
    if (
        event not in ("promote", "retire", "suspect", "superseded_by", "rechecked_by")
        or not reason.strip()
    ):
        raise RecordError("unknown status event or empty reason")
    if (event in ("superseded_by", "rechecked_by")) != (replacement is not None):
        raise RecordError("supersession needs a replacement finding")

    def check(rows: list[dict[str, object]]) -> None:
        # every test reads the rows under the append's lock, so two runs cannot both pass
        now = derive_status(rows, finding_id)
        found = next(r for r in rows if r.get("id") == finding_id)
        if event in ("suspect", "superseded_by", "rechecked_by"):
            if now == "superseded":
                raise AlreadySuperseded(f"{finding_id} is already superseded")
            if replacement is not None:
                if replacement == finding_id:
                    raise RecordError("a finding cannot replace itself")
                ids = [str(r["id"]) for r in rows if r.get("row") == "finding"]
                if replacement not in ids:
                    raise RecordError(f"no finding {replacement}")
                if ids.index(replacement) <= ids.index(finding_id):
                    raise RecordError("a replacement must be a later finding than it replaces")
                if derive_status(rows, replacement) == "superseded":
                    raise RecordError(f"{replacement} is itself superseded")
            return
        if event == "promote" and found["engine"] != "explore":
            raise RecordError(
                "a campaign finding cannot be promoted: it did not pass the code's rule"
            )
        allowed = {"promote": ("lead",), "retire": ("lead", "screen")}[event]
        if now not in allowed:
            raise RecordError(f"cannot {event} {finding_id}: it is {now}")
        if event == "promote":
            if promotion is None:
                raise RecordError("a promotion needs its rule (explore config)")
            if why := check_promotion(found, promotion):
                raise RecordError(
                    f"{finding_id} does not clear the promotion bar: " + "; ".join(why)
                )

    return append(
        path,
        {
            "row": "status",
            "finding_id": finding_id,
            "event": event,
            "reason": reason,
            "known_at": _utc(known_at),
            **({"replacement": replacement} if replacement is not None else {}),
        },
        check,
    )


def _sign(x: float | None) -> int:
    return 0 if x is None or math.isnan(x) or x == 0 else (1 if x > 0 else -1)


def finding_from_look(
    plan: dict[str, object], result: dict[str, object], looks: list[dict[str, object]]
) -> dict[str, object]:
    """The finding row for one answered look (pure).

    A result row from the two tiers has a `label` (interesting, nothing seen or too few
    independent events): `interesting` is an `effect` finding, the others `null`. A row from
    before the tiers has `passed`, which maps as it always did (pass: effect, else null) and
    is never rewritten; old finding rows read as written.

    Several horizons give one row: the headline numbers are those of the horizon with the
    smallest |same-date t| (a pass needs every horizon, so the weakest tells the truth).
    """
    heads = list(result["headline"])  # type: ignore[call-overload]
    params: dict[str, object] = plan["parameters"]  # type: ignore[assignment]
    outcome = str(params["outcome"])

    def strength(h: dict[str, object]) -> float:
        t = h["same_date_t"]
        if not isinstance(t, int | float) or math.isnan(t):
            return 0.0  # no t is the weakest horizon, never the strongest
        return abs(t)

    weak = min(heads, key=strength) if heads else {}
    label = result.get("label")
    passed = (label == "interesting") if label is not None else bool(result["passed"])
    plans = [p for p in looks if p.get("kind") == "plan"]
    effect = weak.get("same_date_diff")
    reasons = "; ".join(str(x) for x in result.get("pass_reasons", []))  # type: ignore[attr-defined]
    if label is not None:
        verdict = f"read as: {label}"
    else:
        verdict = "passed the code's rule" if passed else f"did not pass: {reasons}"
    statement = (
        f"{plan['name']}: {outcome} at h{weak.get('horizon')}, same-date effect {effect}, "
        f"t {weak.get('same_date_t')}, {weak.get('independent')} independent events; {verdict}"
    )
    row: dict[str, object] = {
        "data_use": plan.get("data_use", "own"),
        "known_at": datetime.fromisoformat(str(result["at"])).astimezone(UTC).isoformat(),
        "question_id": plan["question_id"],
        "look_ids": [plan["look_id"]],
        "kind": "effect" if passed else "null",
        "target": target_kind(outcome),
        "statement": statement,
        "spec_sha256": plan["fingerprint"],
        "frame_fingerprint": None,
        "engine": "explore",
        "window": result["window"],
        "effect": weak.get("diff"),
        "same_date_effect": effect,
        "t": weak.get("same_date_t"),
        "n_events": weak.get("events"),
        "n_independent": weak.get("independent"),
        "era_signs": [_sign(e) for e in weak.get("era_diffs", [])],
        "by_horizon": [
            {k: h[k] for k in ("horizon", "events", "independent", "same_date_diff", "same_date_t")}
            for h in heads
        ],
        "incremental_oos": None,
        "residual_hotspots": [],
        "data_gaps": [],
        "looks_in_question": sum(1 for p in plans if p["question_id"] == plan["question_id"]),
        "looks_total": len(plans),
        "reason": reasons,
        "supersedes": None,
    }
    if label is not None:  # new rows only: old rows keep their shape
        row["label"] = label
        row["expected_sign"] = plan.get("expected_sign")
        row["intervals"] = result.get("intervals", [])
        # the counts saved with the result (what its report printed), not those of the plans
        # present when this finding is written, which a parallel look may have grown
        row["looks_in_question"] = result.get("looks_in_question", row["looks_in_question"])
        row["followups_in_question"] = result.get(
            "followups_in_question",
            sum(
                1 for p in plans if p["question_id"] == plan["question_id"] and p.get("prompted_by")
            ),
        )
    return row


def _check_campaign(
    window: tuple[str, str],
    n_events: int,
    n_independent: int,
    era_signs: list[int],
    looks_in_question: int,
    looks_total: int,
) -> None:
    """Refuse an entry whose counts, window or era signs cannot be real."""
    if n_events < 0 or n_independent < 0 or n_independent > n_events:
        raise RecordError("events and independent events must be >= 0, independent <= events")
    if looks_in_question < 0 or looks_total < looks_in_question:
        raise RecordError("looks in the question must be >= 0 and no more than the looks total")
    try:
        start, end = (date.fromisoformat(w) for w in window)
    except ValueError:
        raise RecordError(f"window must be two YYYY-MM-DD dates, got {window}") from None
    if start > end:
        raise RecordError(f"window starts after it ends: {window}")
    if any(e not in (-1, 0, 1) for e in era_signs):
        raise RecordError("each era sign is -1, 0 or +1")


def record_campaign(
    path: Path,
    *,
    known_at: datetime,
    folder: Path,
    question_id: str,
    statement: str,
    kind: str,
    target: str,
    window: tuple[str, str],
    effect: float | None,
    t: float | None,
    n_events: int,
    n_independent: int,
    era_signs: list[int],
    looks_in_question: int,
    looks_total: int,
    data_gaps: list[str] | None = None,
    topics: list[str] | None = None,
    informs: list[str] | None = None,
    method: str | None = None,
    inputs: list[str] | None = None,
    population: str | None = None,
    market_state: str | None = None,
    market_state_known_at: datetime | None = None,
    value: dict[str, str] | None = None,
    question_resolution: str | None = None,
    data_use: str = "research_only:unspecified",
) -> dict[str, object]:
    """Enter an outside campaign's aggregates, with its folder and the hash of its LOOKLOG.

    The LOOKLOG is read from `folder/LOOKLOG.txt` and hashed by code; a folder without one is
    refused. Nothing but these aggregates is stored.
    """
    _check_campaign(window, n_events, n_independent, era_signs, looks_in_question, looks_total)
    if question_resolution not in (None, "resolved", "open"):
        raise RecordError("question resolution must be resolved or open")
    folder = folder.resolve()
    log = folder / "LOOKLOG.txt"
    if not log.is_file():
        raise RecordError(f"no LOOKLOG.txt in {folder}")
    return append_finding(
        path,
        {
            "data_use": data_use,
            "known_at": _utc(known_at),
            "question_id": question_id,
            "question_resolution": question_resolution,
            "look_ids": [],
            "kind": kind,
            "target": target,
            "statement": statement,
            "spec_sha256": None,
            "frame_fingerprint": None,
            "engine": "campaign",
            "campaign": {
                "folder": str(folder),
                "looklog_sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
            },
            "window": list(window),
            "effect": effect,
            "same_date_effect": None,
            "t": t,
            "n_events": n_events,
            "n_independent": n_independent,
            "era_signs": era_signs,
            "incremental_oos": None,
            "residual_hotspots": [],
            "data_gaps": data_gaps or [],
            "looks_in_question": looks_in_question,
            "looks_total": looks_total,
            "reason": "",
            "supersedes": None,
            "topics": topics or [],
            "informs": informs or [],
            "method": method,
            "inputs": inputs or [],
            "population": population,
            "market_state": market_state,
            "market_state_known_at": _utc(market_state_known_at) if market_state_known_at else None,
            "value": value or {},
        },
    )


def format_findings(rows: list[dict[str, object]]) -> str:
    """One line per finding with its derived status; a count and the chain state first."""
    found = [r for r in rows if r["row"] == "finding"]
    out = [f"{len(found)} finding(s); chain verified"]
    for r in found:
        status = derive_status(rows, str(r["id"]))
        if status == "superseded":
            status = f"superseded(by {replacement_of(rows, str(r['id']))})"
        out.append(
            f"{r['id']}  {r['known_at']}  {status}  "
            f"{r['kind']}  target={r['target']}  {r['engine']}  "
            f"looks {r['looks_in_question']} of {r['looks_total']}"
            + (
                f" ({r['followups_in_question']} follow-ups)"
                if "followups_in_question" in r
                else ""
            )
            + f"  {r['statement']}"
        )
    return "\n".join(out)
