"""The two tiers of an event look (#3784 amendment B and C), computed by code from config.

**Exploration** has no bar. A look reports its effect, `n`, `n_independent` and a
cluster-robust interval at `explore.interval_level`, plus a plain label: `interesting`
(every horizon's interval leaves zero), `nothing seen`, or `too few independent events`
(a horizon has fewer independent events than `explore.label_min_independent`, fewer
clusters than `explore.min_clusters`, or no interval). The label is never pass or fail,
and no look is refused for a weak result.

**Promotion** to a paper screen is a separate check (`check_promotion`, enforced where a
finding is promoted, `discovery.records.append_status`): at every horizon the same-date
|t| is at least `explore.promote_min_abs_t`, at least `explore.promote_min_independent`
independent events were read, and the effect has the same sign in more than
`explore.promote_min_era_share` of the eras, with at least `explore.min_clusters`
clusters per horizon. Forward paper, with its control book, is the
real test; real money stays on the owner's word.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date
from statistics import NormalDist

from tradepartner.config import ExploreConfig
from tradepartner.explore.engine import Row
from tradepartner.explore.stats import student_t_cdf, student_t_quantile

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
    # clusters below which a horizon reads too few (#3891)
    min_clusters: int = 2

    @classmethod
    def from_config(cls, cfg: ExploreConfig) -> LookRule:
        return cls(cfg.interval_level, cfg.label_min_independent, tuple(cfg.eras), cfg.min_clusters)

    def as_json(self) -> dict[str, object]:
        d = asdict(self)
        d["eras"] = [[a.isoformat(), b.isoformat()] for a, b in self.eras]
        return d


@dataclass(frozen=True)
class Reading:
    """A look's label, with the per-horizon intervals behind it."""

    label: str
    # horizon, low, high (None: no interval), level, clusters (G; the reference is t(G - 1))
    intervals: list[dict[str, object]]


def _finite(x: float | None) -> bool:
    return x is not None and math.isfinite(x)


def interval(
    diff: float | None, se: float | None, level: float, clusters: int
) -> tuple[float, float] | None:
    """An interval around `diff` from the cluster-robust `se` of `clusters` clusters G,
    with the t(G - 1) quantile (#3891): a normal quantile is too narrow with few clusters.
    None without a finite difference and SE or with fewer than two clusters."""
    if not _finite(diff) or not _finite(se) or clusters < 2:
        return None
    assert diff is not None and se is not None
    q = student_t_quantile(0.5 + level / 2, clusters - 1)
    return diff - q * se, diff + q * se


def normal_scale_t(t: float, clusters: int) -> float:
    """`t` read against t(G - 1) and mapped to the normal scale, `Phi^-1(F_{G-1}(t))`, so
    a bar written as a normal t (2.0) keeps its one-sided tail with few clusters (#3891).
    NaN with fewer than two clusters; finite for any finite `t`."""
    if clusters < 2 or not math.isfinite(t):
        return math.nan
    p = min(max(student_t_cdf(t, clusters - 1), 1e-300), 1.0 - 1e-16)
    return NormalDist().inv_cdf(p)


def read_look(rows: list[Row], rule: LookRule) -> Reading:
    """Label a look from its rows; the same inputs always give the same label."""
    spans: list[dict[str, object]] = []
    few = not rows
    clear = bool(rows)
    for r in rows:
        # the same-date difference (market and date effects out) with its own clustered SE;
        # a look with no comparison has only drift against zero, so it can never be interesting
        iv = (
            interval(r.same_date_diff, r.same_date_se, rule.interval_level, r.same_date_clusters)
            if r.comparison_n
            else None
        )
        spans.append(
            {
                "horizon": r.horizon,
                "low": None if iv is None else iv[0],
                "high": None if iv is None else iv[1],
                "level": rule.interval_level,
                "clusters": r.same_date_clusters,
            }
        )
        if r.independent < rule.min_independent:
            few = True  # the event floor comes first, with or without a comparison
        elif r.comparison_n and r.same_date_clusters < rule.min_clusters:
            few = True  # too few clusters for a cluster-robust interval to mean much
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

    min_abs_t: float  # on the normal scale: the same-date t is read against t(G - 1)
    min_independent: int
    era_share: float  # the same-sign eras must be MORE than this share of all eras
    min_clusters: int = 2

    @classmethod
    def from_config(cls, cfg: ExploreConfig) -> PromotionRule:
        return cls(
            cfg.promote_min_abs_t,
            cfg.promote_min_independent,
            cfg.promote_min_era_share,
            cfg.min_clusters,
        )


def _sign(x: object) -> int:
    if not isinstance(x, int | float) or isinstance(x, bool) or not math.isfinite(x) or x == 0:
        return 0
    return 1 if x > 0 else -1


def check_promotion(finding: dict[str, object], rule: PromotionRule) -> list[str]:
    """Why a finding may not be promoted; empty when it clears the bar (pure).

    Reads the finding row only: `by_horizon` (same-date t and independent events per
    horizon), `intervals` (each horizon's clusters G), `same_date_effect` (its sign is the
    sign to hold) and `era_signs`. The |t| bar is on the normal scale: |t| is read against
    t(G - 1) first (`normal_scale_t`, #3891), and G must reach `min_clusters`. A row with
    no cluster count (written before #3891) cannot be promoted until its question is run
    again as a new look.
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
    spans = finding.get("intervals")
    clusters_of = {
        s.get("horizon"): s.get("clusters")
        for s in (spans if isinstance(spans, list) else [])
        if isinstance(s, dict)
    }
    for h in heads:
        t, name = h.get("same_date_t"), f"h{h.get('horizon')}"
        g = clusters_of.get(h.get("horizon"))
        if not isinstance(g, int) or isinstance(g, bool):
            why.append(
                f"{name}: no cluster count recorded (a look from before #3891: "
                "run the question again as a new look)"
            )
        elif g < rule.min_clusters:
            why.append(f"{name}: fewer than {rule.min_clusters} clusters ({g})")
        elif (
            not isinstance(t, int | float)
            or not math.isfinite(t)
            or abs(normal_scale_t(abs(t), g)) < rule.min_abs_t
        ):
            why.append(f"{name}: same-date |t| below {rule.min_abs_t:g} on t({g - 1})")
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
