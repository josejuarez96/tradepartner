"""Small-cluster inference for explore looks (#3891): t(G - 1) and a floor of 8 clusters.

Why the reference changed. An exploration interval and the promotion |t| bar read a
cluster-robust same-date SE. With few clusters G that SE is noisy and a normal quantile is
too narrow, so a look with no effect reads "interesting" too often. Two harnesses say so.

The parked event-study calibration (branch `fix/3679-event-study-se-calibration`, PR #3703,
`tests/research/event_study/test_se_method.py`; seeded, 1,500 replications, true mean 0)
measured rejection at 1.645 / 1.0 (nominal .05 / .159):

| design                                         | flat (HH) SE          | quarter-cluster t(G-1) |
|------------------------------------------------|-----------------------|------------------------|
| 1 bunched iid, 3,000 events                    | .081 / .198, NaN 14   | .049 / .161, NaN 0     |
| 2 overlapping 60-session holds + session shocks| .088 / .211, NaN 1    | .069 / .199, NaN 0     |
| 3 sparse, 60 events                            | .085 / .190, NaN 12   | .055 / .156, NaN 0     |

The flat SE rejects about 8% where 5% is intended; the clustered t with a t(G - 1)
reference and at least 8 clusters (its `min_quarters=8`) stays in the 3-SE band. That run
is where `explore.min_clusters = 8` comes from.

This file's own harness runs explore's `stats.cluster_mean` (the same-date SE) on G
clusters of 20 events, each cluster sharing a N(0, 1) shock over N(0, 1) noise, true mean
0, and counts how often the 90% interval leaves zero (nominal .10). Seed 3891, 4,000
replications, normal quantile / t(G - 1):

| G  | normal | t(G - 1) |
|----|--------|----------|
| 4  | .201   | .106     |
| 5  | .176   | .104     |
| 8  | .144   | .095     |
| 12 | .125   | .098     |
| 30 | .111   | .098     |

The test below re-measures G = 5 and G = 8 at 2,000 replications (3-SE band
[.080, .120]): .175 / .098 and .153 / .106.
"""

from __future__ import annotations

import math
from statistics import NormalDist

import numpy as np
import pytest

from tradepartner.config import Settings
from tradepartner.explore import stats
from tradepartner.explore.engine import Row
from tradepartner.explore.passrule import (
    INTERESTING,
    TOO_FEW,
    LookRule,
    PromotionRule,
    check_promotion,
    interval,
    normal_scale_t,
    read_look,
)

RULE = LookRule.from_config(Settings(_env_file=None).explore)
PROMO = PromotionRule.from_config(Settings(_env_file=None).explore)


def _row(clusters: int) -> Row:
    return Row(
        horizon=5,
        events=500,
        dates=200,
        independent=150,
        blocks=30,
        mean_event=0.01,
        median_event=0.01,
        mean_comparison=0.0,
        median_comparison=0.0,
        comparison_n=900,
        diff=0.01,
        se=0.002,
        t=5.0,
        same_date_diff=0.01,
        same_date_t=3.5,
        same_date_dates=200,
        clusters=30,
        same_date_se=0.01 / 3.5,
        same_date_clusters=clusters,
    )


def _finding(t: float, clusters: int | None) -> dict[str, object]:
    spans = [] if clusters is None else [{"horizon": 5, "clusters": clusters}]
    return {
        "same_date_effect": 0.01,
        "era_signs": [1, 1, -1],
        "by_horizon": [{"horizon": 5, "independent": 150, "same_date_t": t}],
        "intervals": spans,
    }


def test_student_t_distribution() -> None:
    assert stats.student_t_cdf(0.0, 7) == pytest.approx(0.5)
    assert stats.student_t_cdf(1.0, 1) == pytest.approx(0.75)  # Cauchy
    assert stats.student_t_cdf(2.0, 5) == pytest.approx(0.9490302606, abs=1e-9)
    assert stats.student_t_quantile(0.95, 18) == pytest.approx(1.7340636, abs=1e-6)
    assert stats.student_t_quantile(0.95, 10_000) == pytest.approx(1.6449, abs=1e-3)
    with pytest.raises(ValueError, match="df"):
        stats.student_t_cdf(1.0, 0)


def test_the_interval_uses_t_with_g_minus_one_degrees_of_freedom() -> None:
    low, high = interval(0.0, 1.0, 0.90, 5)  # type: ignore[misc]
    assert high == pytest.approx(2.1318, abs=1e-4) and low == pytest.approx(-high)
    assert interval(0.0, 1.0, 0.90, 1) is None  # one cluster: no interval


def test_fewer_than_eight_clusters_reads_too_few() -> None:
    assert Settings(_env_file=None).explore.min_clusters == 8
    assert read_look([_row(7)], RULE).label == TOO_FEW
    assert read_look([_row(8)], RULE).label == INTERESTING


def test_promotion_reads_t_against_t_g_minus_one() -> None:
    assert check_promotion(_finding(2.1, 30), PROMO) == []
    # 2.1 on t(9) is 1.84 on the normal scale: under the 2.0 bar
    assert normal_scale_t(2.1, 10) == pytest.approx(1.84, abs=0.01)
    assert any("below 2" in why for why in check_promotion(_finding(2.1, 10), PROMO))
    assert any("fewer than 8 clusters" in w for w in check_promotion(_finding(9.0, 7), PROMO))
    assert any("no cluster count" in w for w in check_promotion(_finding(9.0, None), PROMO))


def test_min_clusters_comes_from_config_and_is_validated() -> None:
    loose = Settings(_env_file=None, explore={"min_clusters": 3}).explore
    assert read_look([_row(5)], LookRule.from_config(loose)).label == INTERESTING
    assert check_promotion(_finding(9.0, 5), PromotionRule.from_config(loose)) == []
    with pytest.raises(ValueError):
        Settings(_env_file=None, explore={"min_clusters": 1})


def _miss_rates(g: int, reps: int, seed: int = 3891) -> tuple[float, float]:
    """Null harness: how often the 90% interval leaves zero, normal and t(G - 1)."""
    rng = np.random.default_rng(seed)
    cluster = [str(i // 20) for i in range(g * 20)]
    z, q = NormalDist().inv_cdf(0.95), stats.student_t_quantile(0.95, g - 1)
    normal = student = 0
    for _ in range(reps):
        y = rng.normal(0.0, 1.0, g * 20) + np.repeat(rng.normal(0.0, 1.0, g), 20)
        mean, se, _ = stats.cluster_mean(list(y), cluster)
        normal += abs(mean) > z * se
        student += abs(mean) > q * se
    return normal / reps, student / reps


@pytest.mark.parametrize("g", [5, 8])
def test_t_g_minus_one_is_sized_where_the_normal_is_not(g: int) -> None:
    reps = 2000
    half = 3 * math.sqrt(0.10 * 0.90 / reps)
    normal, student = _miss_rates(g, reps)
    assert 0.10 - half <= student <= 0.10 + half
    assert normal > 0.10 + half  # the old reference over-rejects: the test has teeth
