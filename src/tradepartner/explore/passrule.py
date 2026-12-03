"""The two tiers of an event look (#3784 amendment B and C), computed by code from config.

**Exploration** has no bar. A look reports its effect, `n`, `n_independent` and a
cluster-robust interval at `explore.interval_level`, plus a plain label: `interesting`
(every horizon's interval leaves zero), `nothing seen`, or `too few independent events`
(a horizon has fewer independent events than `explore.label_min_independent`, or no
interval). The label is never pass or fail, and no look is refused for a weak result.

**Promotion** to a paper screen is a separate check (`check_promotion`, enforced where a
finding is promoted, `discovery.records.append_status`): at every horizon the same-date
|t| is at least `explore.promote_min_abs_t`, at least `explore.promote_min_independent`
independent events were read, and the effect has the same sign in more than
`explore.promote_min_era_share` of the eras. Forward paper, with its control book, is the
real test; real money stays on the owner's word.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date
from statistics import NormalDist

from tradepartner.config import ExploreConfig
from tradepartner.explore.engine import Row

INTERESTING = "interesting"
NOTHING = "nothing seen"
TOO_FEW = "too few independent events"
LABELS = (INTERESTING, NOTHING, TOO_FEW)


@dataclass(frozen=True)
class LookRule:
    """What labels an exploration look, fixed (and logged) before the read."""

    interval_level: float
    min_independent: int
    # not a bar any more; kept so saved era signs can be read against their dates
    eras: tuple[tuple[date, date], ...] = ()

    @classmethod
    def from_config(cls, cfg: ExploreConfig) -> LookRule:
        return cls(cfg.interval_level, cfg.label_min_independent, tuple(cfg.eras))

    def as_json(self) -> dict[str, object]:
        d = asdict(self)
        d["eras"] = [[a.isoformat(), b.isoformat()] for a, b in self.eras]
        return d


@dataclass(frozen=True)
class Reading:
    """A look's label, with the per-horizon intervals behind it."""

    label: str
    intervals: list[dict[str, object]]  # horizon, low, high (None: no interval), level


def _finite(x: float | None) -> bool:
    return x is not None and math.isfinite(x)


def interval(diff: float | None, se: float | None, level: float) -> tuple[float, float] | None:
    """A normal-approximation interval around `diff` from the cluster-robust `se`."""
    if not _finite(diff) or not _finite(se):
        return None
    assert diff is not None and se is not None
    z = NormalDist().inv_cdf(0.5 + level / 2)
    return diff - z * se, diff + z * se


def read_look(rows: list[Row], rule: LookRule) -> Reading:
    """Label a look from its rows; the same inputs always give the same label."""
    spans: list[dict[str, object]] = []
    few = not rows
    clear = bool(rows)
    for r in rows:
        # the same-date difference (market and date effects out) with its own clustered SE;
        # a look with no comparison has only drift against zero, so it can never be interesting
        iv = (
            interval(r.same_date_diff, r.same_date_se, rule.interval_level)
            if r.comparison_n
            else None
        )
        spans.append(
            {
                "horizon": r.horizon,
                "low": None if iv is None else iv[0],
                "high": None if iv is None else iv[1],
                "level": rule.interval_level,
            }
        )
        if r.independent < rule.min_independent:
            few = True  # the event floor comes first, with or without a comparison
        elif not r.comparison_n:
            clear = False
        elif iv is None:
            few = True
        elif not (iv[0] > 0 or iv[1] < 0):
            clear = False
    if few:
        return Reading(TOO_FEW, spans)
    return Reading(INTERESTING if clear else NOTHING, spans)


@dataclass(frozen=True)
class PromotionRule:
    """The bar a finding must clear to become a paper screen."""

    min_abs_t: float
    min_independent: int
    era_share: float  # the same-sign eras must be MORE than this share of all eras

    @classmethod
    def from_config(cls, cfg: ExploreConfig) -> PromotionRule:
        return cls(cfg.promote_min_abs_t, cfg.promote_min_independent, cfg.promote_min_era_share)


def _sign(x: object) -> int:
    if not isinstance(x, int | float) or isinstance(x, bool) or not math.isfinite(x) or x == 0:
        return 0
    return 1 if x > 0 else -1


def check_promotion(finding: dict[str, object], rule: PromotionRule) -> list[str]:
    """Why a finding may not be promoted; empty when it clears the bar (pure).

    Reads the finding row only: `by_horizon` (same-date t and independent events per
    horizon), `same_date_effect` (its sign is the sign to hold) and `era_signs`.
    """
    why: list[str] = []
    heads = finding.get("by_horizon")
    if not isinstance(heads, list) or not heads:
        return ["no horizons recorded"]
    sign = _sign(finding.get("same_date_effect"))
    if sign == 0:
        why.append("no same-date effect")
    registered = {"+": 1, "-": -1}.get(str(finding.get("expected_sign")))
    if registered is not None and sign and sign != registered:
        why.append("the effect has the opposite sign to the one registered in the plan")
    for h in heads:
        t, name = h.get("same_date_t"), f"h{h.get('horizon')}"
        if not isinstance(t, int | float) or not math.isfinite(t) or abs(t) < rule.min_abs_t:
            why.append(f"{name}: same-date |t| below {rule.min_abs_t:g}")
        elif sign and _sign(t) != sign:
            why.append(f"{name}: same-date sign differs from the finding's")
        n = h.get("independent")
        if not isinstance(n, int | float) or n < rule.min_independent:
            why.append(f"{name}: fewer than {rule.min_independent} independent events")
    eras = finding.get("era_signs")
    if not isinstance(eras, list) or not eras:
        why.append("no era effects recorded")
    elif sign and sum(1 for e in eras if _sign(e) == sign) <= rule.era_share * len(eras):
        why.append("the effect does not keep its sign in a majority of eras")
    return why
