"""The question file: a TOML document parsed into plain dataclasses."""

from __future__ import annotations

import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from tradepartner.explore.conditions import CONDITIONS, validate_condition

OUTCOMES = ("forward_return", "excess_spy", "excess_comparison", "vol_change")
PRICE_VINTAGE_RULE = "event_day_actions_v1"
COMPARISONS = ("all_other", "same_date_fail", "conditions")


class QuestionError(ValueError):
    """A question file that cannot be run (refused before any read)."""


@dataclass(frozen=True)
class Condition:
    """One named built-in condition with its parameters (defaults filled in)."""

    name: str
    params: Mapping[str, Any]


@dataclass(frozen=True)
class Universe:
    """Eligibility filters; `end` is clipped to the holdout cut when one exists."""

    min_price: float = 0.0
    min_median_dollar_volume: float = 0.0
    common_only: bool = False
    top_n_by_liquidity: int | None = None
    start: date | None = None
    end: date | None = None


@dataclass(frozen=True)
class Question:
    name: str
    event: tuple[Condition, ...]
    comparison_kind: str | None
    comparison: tuple[Condition, ...]
    outcome: str
    horizons: tuple[int, ...]
    universe: Universe = field(default_factory=Universe)
    # pre-registration fields (#3784): `explore run` refuses a file without them
    question_id: str | None = None
    expected_sign: int | None = None  # +1 or -1: the sign the same-date effect is expected to take
    proposer: str | None = None
    prompted_by: str | None = None  # set on a follow-up: what (look, finding, residual) prompted it

    def fingerprint(
        self,
        cost_bp: float | None,
        delisting_policy: str | None = None,
        jump_guard: dict[str, object] | None = None,
    ) -> str:
        """sha256 of the canonical spec: what is measured, not how the file is spelt.

        The name, the registration fields and the expected sign are left out, so the
        same look under a new name or a flipped sign is still the same look. The delisting
        policy version changes the measured returns, so a run under another version is
        another look (`None`: a caller that does not name one, as before).
        """
        import hashlib

        p = _canonical({**self.params(), "cost_bp": cost_bp or None})  # 0bp is no cost
        p["price_vintage_rule"] = PRICE_VINTAGE_RULE
        if delisting_policy is not None:
            p["delisting_failure_return"] = delisting_policy
        for key in (
            "event",
            "comparison_conditions",
        ):  # AND sets: order and repeats are no new look
            seen = {json.dumps(c, sort_keys=True) for c in p[key]}
            p[key] = sorted(seen)
        p["horizons"] = sorted(set(p["horizons"]))
        if jump_guard is not None and jump_guard.get("enabled"):
            p["jump_guard"] = jump_guard
        body = json.dumps(p, sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()

    def require_registration(self) -> None:
        """Refuse a question that did not say, before the read, what it expects and who asks."""
        missing = [
            k
            for k, v in (
                ("question_id", self.question_id),
                ("expected_sign", self.expected_sign),
                ("proposer", self.proposer),
            )
            if v is None
        ]
        if missing:
            raise QuestionError(
                f"a question must be pre-registered: missing {', '.join(missing)} "
                '(top-level keys; expected_sign is "+" or "-")'
            )

    def params(self) -> dict[str, Any]:
        """The parsed question as plain JSON-able data (what the log records)."""

        def cond(cs: tuple[Condition, ...]) -> list[dict[str, Any]]:
            return [{"condition": c.name, **c.params} for c in cs]

        return {
            "event": cond(self.event),
            "comparison": self.comparison_kind,
            "comparison_conditions": cond(self.comparison),
            "outcome": self.outcome,
            "horizons": list(self.horizons),
            "universe": {
                k: (v.isoformat() if isinstance(v, date) else v)
                for k, v in vars(self.universe).items()
                if k != "top_n_by_liquidity" or v is not None
            },
        }

    def needs(self) -> set[str]:
        """Extra data the conditions read: `f4` (Form 4) and/or `facts`."""
        return {n for c in (*self.event, *self.comparison) for n in CONDITIONS[c.name].needs}


def _canonical(x: Any) -> Any:
    """Equivalent numbers spell alike: 0 and 0.0, 5 and 5.0 hash the same (bools stay bools)."""
    if isinstance(x, bool):
        return x
    if isinstance(x, float):
        return int(x) if x.is_integer() else x
    if isinstance(x, dict):
        return {k: _canonical(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_canonical(v) for v in x]
    return x


def _conditions(rows: Any, where: str) -> tuple[Condition, ...]:
    if not isinstance(rows, list) or not rows:
        raise QuestionError(f"{where}: needs at least one [[...]] condition")
    out = []
    for row in rows:
        if not isinstance(row, dict):
            raise QuestionError(f"{where}: each condition must be a table")
        row = dict(row)
        name = row.pop("condition", None)
        try:
            out.append(Condition(str(name), validate_condition(name, row, where)))
        except ValueError as exc:
            raise QuestionError(str(exc)) from None
    return tuple(out)


def _table(d: Mapping[str, Any], key: str) -> dict[str, Any]:
    v = d.get(key)
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise QuestionError(f"`{key}` must be a table")
    return v


def _number(u: Mapping[str, Any], key: str) -> float:
    v = u.get(key, 0.0)
    if isinstance(v, bool) or not isinstance(v, int | float):
        raise QuestionError(f"universe.{key} must be a number")
    return float(v)


def _day(u: Mapping[str, Any], key: str) -> date | None:
    v = u.get(key)
    if v is not None and (isinstance(v, datetime) or not isinstance(v, date)):
        raise QuestionError(f"universe.{key} must be a date (YYYY-MM-DD)")
    return v


def parse_question(text: str) -> Question:
    """Parse and validate a question file's text; `QuestionError` names the problem."""
    try:
        d = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise QuestionError(f"not valid TOML: {exc}") from None
    name = d.get("name")
    if not isinstance(name, str) or not name.strip():
        raise QuestionError("`name` is required")
    event = _conditions(d.get("event"), "event")
    cmp_tbl = _table(d, "comparison")
    kind = cmp_tbl.get("kind")
    if kind is not None and kind not in COMPARISONS:
        raise QuestionError(f"comparison.kind must be one of {COMPARISONS}")
    cmp_conds: tuple[Condition, ...] = ()
    if kind == "conditions":
        cmp_conds = _conditions(cmp_tbl.get("condition"), "comparison")
    out_tbl = _table(d, "outcome")
    outcome = out_tbl.get("kind", "forward_return")
    if outcome not in OUTCOMES:
        raise QuestionError(f"outcome.kind must be one of {OUTCOMES}")
    if outcome == "excess_comparison" and kind is None:
        raise QuestionError("outcome excess_comparison needs a [comparison]")
    hs = out_tbl.get("horizons", [out_tbl["horizon"]] if "horizon" in out_tbl else [20])
    if (
        not isinstance(hs, list)
        or not hs
        or any(isinstance(h, bool) or not isinstance(h, int) or h < 1 for h in hs)
    ):
        raise QuestionError("outcome.horizons must be positive whole sessions")
    u = _table(d, "universe")
    bad = set(u) - {
        "min_price",
        "min_median_dollar_volume",
        "common_only",
        "top_n_by_liquidity",
        "start",
        "end",
    }
    if bad:
        raise QuestionError(f"unknown universe keys: {sorted(bad)}")
    common_only = u.get("common_only", False)
    if not isinstance(common_only, bool):
        raise QuestionError("universe.common_only must be true or false")
    top_n = u.get("top_n_by_liquidity")
    if top_n is not None and (isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1):
        raise QuestionError("universe.top_n_by_liquidity must be a positive whole number")
    sign = d.get("expected_sign")
    if sign is not None and sign not in ("+", "-"):
        raise QuestionError('expected_sign must be "+" or "-"')
    reg = {}
    for key in ("question_id", "proposer", "prompted_by"):
        v = d.get(key)
        if v is not None and (not isinstance(v, str) or not v.strip()):
            raise QuestionError(f"`{key}` must be a non-empty string")
        reg[key] = None if v is None else v.strip()
    return Question(
        name=name.strip(),
        event=event,
        comparison_kind=kind,
        comparison=cmp_conds,
        outcome=outcome,
        horizons=tuple(hs),
        universe=Universe(
            min_price=_number(u, "min_price"),
            min_median_dollar_volume=_number(u, "min_median_dollar_volume"),
            common_only=common_only,
            top_n_by_liquidity=top_n,
            start=_day(u, "start"),
            end=_day(u, "end"),
        ),
        question_id=reg["question_id"],
        expected_sign=None if sign is None else (1 if sign == "+" else -1),
        proposer=reg["proposer"],
        prompted_by=reg["prompted_by"],
    )


def load_question(path: Path) -> tuple[Question, str]:
    """Read and parse a question file; also returns the file's sha256 hex digest."""
    import hashlib

    raw = path.read_bytes()
    return parse_question(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()
