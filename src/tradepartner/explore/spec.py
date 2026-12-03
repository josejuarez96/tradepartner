"""The question file: a TOML document parsed into plain dataclasses."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from tradepartner.explore.conditions import CONDITIONS, validate_condition

OUTCOMES = ("forward_return", "excess_spy", "excess_comparison", "vol_change")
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
            },
        }

    def needs(self) -> set[str]:
        """Extra data the conditions read: `f4` (Form 4) and/or `facts`."""
        return {n for c in (*self.event, *self.comparison) for n in CONDITIONS[c.name].needs}


def _conditions(rows: Any, where: str) -> tuple[Condition, ...]:
    if not isinstance(rows, list) or not rows:
        raise QuestionError(f"{where}: needs at least one [[...]] condition")
    out = []
    for row in rows:
        row = dict(row)
        name = row.pop("condition", None)
        try:
            out.append(Condition(str(name), validate_condition(name, row, where)))
        except ValueError as exc:
            raise QuestionError(str(exc)) from None
    return tuple(out)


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
    cmp_tbl = d.get("comparison") or {}
    kind = cmp_tbl.get("kind")
    if kind is not None and kind not in COMPARISONS:
        raise QuestionError(f"comparison.kind must be one of {COMPARISONS}")
    cmp_conds: tuple[Condition, ...] = ()
    if kind == "conditions":
        cmp_conds = _conditions(cmp_tbl.get("condition"), "comparison")
    out_tbl = d.get("outcome") or {}
    outcome = out_tbl.get("kind", "forward_return")
    if outcome not in OUTCOMES:
        raise QuestionError(f"outcome.kind must be one of {OUTCOMES}")
    if outcome == "excess_comparison" and kind is None:
        raise QuestionError("outcome excess_comparison needs a [comparison]")
    hs = out_tbl.get("horizons", [out_tbl["horizon"]] if "horizon" in out_tbl else [20])
    if not hs or any(not isinstance(h, int) or h < 1 for h in hs):
        raise QuestionError("outcome.horizons must be positive whole sessions")
    u = d.get("universe") or {}
    bad = set(u) - {"min_price", "min_median_dollar_volume", "common_only", "start", "end"}
    if bad:
        raise QuestionError(f"unknown universe keys: {sorted(bad)}")
    return Question(
        name=name.strip(),
        event=event,
        comparison_kind=kind,
        comparison=cmp_conds,
        outcome=outcome,
        horizons=tuple(hs),
        universe=Universe(
            min_price=float(u.get("min_price", 0.0)),
            min_median_dollar_volume=float(u.get("min_median_dollar_volume", 0.0)),
            common_only=bool(u.get("common_only", False)),
            start=u.get("start"),
            end=u.get("end"),
        ),
    )


def load_question(path: Path) -> tuple[Question, str]:
    """Read and parse a question file; also returns the file's sha256 hex digest."""
    import hashlib

    raw = path.read_bytes()
    return parse_question(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()
