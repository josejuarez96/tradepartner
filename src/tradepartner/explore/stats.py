"""Summary statistics for an event study: month-clustered inference and independence."""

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
