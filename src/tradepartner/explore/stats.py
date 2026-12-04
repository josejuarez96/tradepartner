"""Summary statistics for an event study: month-clustered inference and independence.

`student_t_cdf` and `student_t_quantile` give the t(G - 1) reference a cluster-robust t
needs with few clusters G (#3891); copied from the parked event-study calibration
(`fix/3679-event-study-se-calibration`, PR #3703), which is not on main."""

from __future__ import annotations

import math

import numpy as np


def _group_sums(values: np.ndarray, cluster: list[str]) -> np.ndarray:
    _, idx = np.unique(np.asarray(cluster), return_inverse=True)
    return np.bincount(idx, weights=values)


def cluster_diff(y: list[float], x: list[bool], cluster: list[str]) -> tuple[float, float, int]:
    """Difference of means `mean(y | x) - mean(y | not x)` with a cluster-robust SE.

    The OLS slope of `y` on the dummy `x`, with the one-way clustered sandwich
    `sqrt(G/(G-1) * sum_g (sum_{i in g} xd_i * u_i)^2) / sum(xd^2)`. Returns
    `(difference, se, number of clusters)`; `se` is NaN with fewer than two clusters.
    """
    yy = np.asarray(y, dtype=float)
    xx = np.asarray(x, dtype=bool)
    if not xx.any() or xx.all():
        return math.nan, math.nan, 0
    m1, m0 = yy[xx].mean(), yy[~xx].mean()
    xd = xx - xx.mean()
    u = yy - np.where(xx, m1, m0)
    sums = _group_sums(xd * u, cluster)
    n_g = len(sums)
    sxx = float((xd**2).sum())
    if n_g < 2 or sxx == 0:
        return float(m1 - m0), math.nan, n_g
    return float(m1 - m0), math.sqrt(float((sums**2).sum()) * n_g / (n_g - 1)) / sxx, n_g


def cluster_mean(y: list[float], cluster: list[str]) -> tuple[float, float, int]:
    """Mean of `y` with a cluster-robust SE (same sandwich with a constant regressor)."""
    yy = np.asarray(y, dtype=float)
    if yy.size == 0:
        return math.nan, math.nan, 0
    mean = float(yy.mean())
    sums = _group_sums(yy - mean, cluster)
    n_g = len(sums)
    if n_g < 2:
        return mean, math.nan, n_g
    return mean, math.sqrt(float((sums**2).sum()) * n_g / (n_g - 1)) / yy.size, n_g


def independent_flags(si: list[int], security: list[str], horizon: int) -> list[bool]:
    """Per event (in the order given): whether it is one of the events `independent_events`
    keeps. Each name keeps its earliest event, then the next that starts at least `horizon`
    sessions later (greedy), so the kept events' outcome windows do not overlap."""
    order = sorted(range(len(si)), key=lambda i: (security[i], si[i]))
    keep = [False] * len(si)
    last: dict[str, int] = {}
    for i in order:
        k = security[i]
        if k not in last or si[i] >= last[k] + horizon:
            keep[i] = True
            last[k] = si[i]
    return keep


def independent_events(si: list[int], security: list[str], horizon: int) -> int:
    """Events left when each name keeps only events whose outcome windows do not overlap.

    An event at session `s` holds its name from `s + 1` to `s + horizon`; the next kept
    event of that name must start after that, at `s + horizon + 1` or later (greedy,
    earliest first). Different names are counted as independent of each other, which is
    generous: events on the same date share the market, so see `date_blocks` too.
    """
    return sum(independent_flags(si, security, horizon))


def date_blocks(si: list[int], horizon: int) -> int:
    """Distinct `horizon`-session blocks that hold at least one event."""
    return len({s // horizon for s in si})


def _betainc(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta `I_x(a, b)` by the continued fraction (Lentz)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    if x > (a + 1.0) / (a + b + 2.0):
        return 1.0 - _betainc(b, a, 1.0 - x)
    tiny = 1e-300
    c, d = 1.0, 1.0 - (a + b) * x / (a + 1.0)
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 500):
        for numerator in (
            m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
            -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1)),
        ):
            d = 1.0 + numerator * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + numerator / (c if abs(c) > tiny else tiny)
            h *= d * c
        if abs(d * c - 1.0) < 1e-14:
            break
    return front * h / a


def student_t_cdf(t: float, df: int) -> float:
    """Student t distribution function with `df` degrees of freedom."""
    if df < 1:
        raise ValueError("df must be at least 1")
    if math.isnan(t):
        return math.nan
    if math.isinf(t):
        return 1.0 if t > 0 else 0.0
    tail = 0.5 * _betainc(df / 2.0, 0.5, df / (df + t * t))
    return 1.0 - tail if t > 0 else tail


def student_t_quantile(p: float, df: int) -> float:
    """Inverse of `student_t_cdf` by bisection, for `0 < p < 1`."""
    if not 0.0 < p < 1.0:
        raise ValueError("p must be in (0, 1)")
    low, high = -1e3, 1e3
    for _ in range(200):
        mid = (low + high) / 2.0
        if student_t_cdf(mid, df) < p:
            low = mid
        else:
            high = mid
    return (low + high) / 2.0
