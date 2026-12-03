"""The pass rule for an event look, computed by code from config (#3784 PR 1).

A look passes only if, at EVERY horizon it asked for: the same-date difference has
|t| at or above the configured floor, its sign is the sign registered in the plan, at
least the configured number of independent events were read, and the same-date
difference has that same sign in every configured era. A look with no comparison has no
same-date difference and cannot pass. Requiring every horizon (not the best one) keeps a
multi-horizon question from buying extra chances.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date

from tradepartner.config import ExploreConfig
from tradepartner.explore.engine import Row


@dataclass(frozen=True)
class PassRule:
    """The thresholds a look is judged by, fixed (and logged) before the read."""

    min_abs_t: float
    min_independent: int
    eras: tuple[tuple[date, date], ...]

    @classmethod
    def from_config(cls, cfg: ExploreConfig) -> PassRule:
        return cls(cfg.pass_min_abs_t, cfg.pass_min_independent, tuple(cfg.eras))

    def as_json(self) -> dict[str, object]:
        d = asdict(self)
        d["eras"] = [[a.isoformat(), b.isoformat()] for a, b in self.eras]
        return d


@dataclass(frozen=True)
class Verdict:
    passed: bool
    reasons: list[str]  # why a look failed, per horizon; empty on a pass


def _sign(x: float | None) -> int:
    return 0 if x is None or math.isnan(x) or x == 0 else (1 if x > 0 else -1)


def evaluate(rows: list[Row], expected_sign: int, rule: PassRule) -> Verdict:
    """Apply `rule` to a look's rows; the same inputs always give the same verdict."""
    reasons: list[str] = []
    if not rows:
        reasons.append("no horizons")
    for r in rows:
        h = f"h{r.horizon}"
        if r.same_date_diff is None or r.same_date_t is None or math.isnan(r.same_date_t):
            reasons.append(f"{h}: no same-date difference")
            continue
        if abs(r.same_date_t) < rule.min_abs_t:
            reasons.append(f"{h}: same-date |t| {abs(r.same_date_t):.2f} < {rule.min_abs_t:g}")
        if _sign(r.same_date_diff) != expected_sign:
            reasons.append(f"{h}: same-date sign differs from the registered sign")
        if r.independent < rule.min_independent:
            reasons.append(f"{h}: {r.independent} independent events < {rule.min_independent}")
        if len(r.era_diffs) != len(rule.eras):
            reasons.append(f"{h}: era effects missing")
        else:
            bad = [
                f"{a}..{b}"
                for (a, b), e in zip(rule.eras, r.era_diffs, strict=True)
                if _sign(e) != expected_sign
            ]
            if bad:
                reasons.append(f"{h}: not the registered sign in era(s) {', '.join(bad)}")
    return Verdict(not reasons, reasons)
