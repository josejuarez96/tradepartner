"""Attribution of resolved predictions (design: issue #3784, component G). Pure: numbers in,
numbers out; the store edge is `attribution_cmd.py`.

Forecast quality (what the name did against its market, sector and screen) is kept apart from
decision quality (what the fill cost against the next open), as amendment 1 asks. Parts are
arithmetic by code on groups made from tags written before the outcome. A group prints at
`min_group_n` rows or more; an explanation is a question for the researcher, never a finding.

The forecast split is a chain of levels, each the return of an average over the same sessions:
market (SPY), the sector's peers, the other names of the same screen and list, and the pick.
Each part is the step between neighbouring levels, so the parts sum to the position's total
return (direction-adjusted). A level the data cannot supply (no sector code, no screen yet) is
left out, and the step spans the gap under a name that says so ("pick vs market"): nothing is
invented and the sum still holds.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import pairwise

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from tradepartner.picks.ledger import Prediction, cluster_labels, clustered_se

#: sum check tolerance (floating point only)
_TOL = 1e-9
MARKET = "market"


class AttributionConfig(BaseSettings):
    """Attribution knobs, from `ATTRIBUTION_*` env vars."""

    model_config = SettingsConfigDict(env_prefix="ATTRIBUTION_", extra="ignore")

    #: a group prints only with at least this many resolved rows (design: 30)
    min_group_n: int = Field(default=30, gt=0)
    #: sessions after entry at which the timing excess is read
    timing_sessions: tuple[int, ...] = (1, 5, 20)
    #: probability bucket edges for the `probability` tag
    probability_edges: tuple[float, ...] = (0.5, 0.7)
    #: hotspots listed for the researcher
    hotspots_n: int = Field(default=5, ge=0)

    @field_validator("timing_sessions")
    @classmethod
    def _positive_sessions(cls, v: tuple[int, ...]) -> tuple[int, ...]:
        """A timing read after zero or fewer sessions has no window: refuse it at load."""
        if not v or any(k < 1 for k in v):
            raise ValueError("timing_sessions must hold at least one session count, each >= 1")
        return v


@dataclass(frozen=True)
class Step:
    """One forecast part: a label and its direction-adjusted return."""

    label: str
    value: float


@dataclass(frozen=True)
class Row:
    """One resolved prediction, attributed."""

    pred: Prediction
    total: float
    steps: tuple[Step, ...]
    #: label -> direction-adjusted excess over the claimed comparison, k sessions after entry
    #: (None where that session has not closed by the read time or data is missing)
    timing: Mapping[int, float | None] = field(default_factory=dict)
    #: whether the sell condition fired: None, because it is free text no code can check
    falsifier_fired: bool | None = None
    #: decision part (traded rows with a known fill): direction-adjusted return given up by
    #: filling away from the next open
    execution: float | None = None


def split(
    sign: float,
    pick: float,
    market: float,
    sector: float | None = None,
    screen: float | None = None,
) -> tuple[Step, ...]:
    """The forecast chain of a position that returned `sign * pick`. Levels left None are
    skipped and the step over the gap is named for the levels it joins. The parts sum to
    `sign * pick`."""
    levels = [(MARKET, market)]
    if sector is not None:
        levels.append(("sector", sector))
    if screen is not None:
        levels.append(("screen", screen))
    levels.append(("pick", pick))
    steps = [Step(MARKET, sign * market)]
    for (lo, a), (hi, b) in pairwise(levels):
        steps.append(Step(f"{hi} vs {lo}", sign * (b - a)))
    return tuple(steps)


def attribute_one(
    pred: Prediction,
    pick: float,
    market: float,
    sector: float | None,
    screen: float | None,
    *,
    timing: Mapping[int, float | None] | None = None,
    execution: float | None = None,
) -> Row:
    """Attribute one resolved prediction (raw long-side returns in, direction applied here)."""
    sign = -1.0 if pred.direction == "short" else 1.0
    steps = split(sign, pick, market, sector, screen)
    total = sign * pick
    if abs(sum(s.value for s in steps) - total) > _TOL:
        raise ValueError(f"{pred.ticker}: parts do not sum to the total")
    return Row(pred, total, steps, dict(timing or {}), None, execution)


def probability_bucket(p: float | None, edges: Sequence[float]) -> str:
    """The pre-outcome probability tag: `none`, or the band between `edges`."""
    if p is None:
        return "none"
    lo = "0"
    for e in sorted(edges):
        if p < e:
            return f"{lo}-{e:g}"
        lo = f"{e:g}"
    return f"{lo}-1"


def tags(cfg: AttributionConfig) -> dict[str, Callable[[Prediction], str]]:
    """Tag name -> its value on a prediction. Only fields the ledger holds before the outcome
    (no `reason_type` exists yet; free text is never a tag)."""
    return {
        "source": lambda p: p.source,
        "screen": lambda p: p.screen or "(none)",
        "comparison": lambda p: p.comparison,
        "direction": lambda p: p.direction,
        "horizon": lambda p: str(p.horizon),
        "probability": lambda p: probability_bucket(p.probability, cfg.probability_edges),
    }


@dataclass(frozen=True)
class Mean:
    """A mean over `n` rows and its clustered standard error (None below two clusters)."""

    n: int
    mean: float
    se: float | None


def _mean(rows: Sequence[Row], values: Sequence[float], horizon: int | None = None) -> Mean:
    """Mean and the ledger's clustered se (`ledger.stat`'s date-block clusters and its
    lag-1 overlap term). `horizon` replaces the predictions' own where the value spans a
    different window (a timing read after k sessions, the fill against the entry open)."""
    preds = [p if horizon is None else replace(p, horizon=horizon) for p in (r.pred for r in rows)]
    labels = cluster_labels(preds)
    span: dict[object, tuple[int, int]] = {}
    for p, lab in zip(preds, labels, strict=True):
        o = p.asof.toordinal()
        lo, hi = span.get(lab, (o, o))
        span[lab] = (min(lo, o), max(hi, o))
    reach = max((p.horizon for p in preds), default=1) * 7 // 5 + 1
    return Mean(len(values), sum(values) / len(values), clustered_se(values, labels, span, reach))


@dataclass(frozen=True)
class Group:
    """Attribution of one tag value. `forecast` and `decision` are separate on purpose."""

    tag: str
    value: str
    n: int
    total: Mean
    forecast: Mapping[str, Mean]
    timing: Mapping[int, Mean]
    execution: Mean | None
    falsifier_known: int


def summarise(tag: str, value: str, rows: Sequence[Row]) -> Group:
    """Means of every part over `rows` (a part averages the rows that have it)."""
    forecast: dict[str, Mean] = {}
    for label in dict.fromkeys(s.label for r in rows for s in r.steps):
        have = [(r, s.value) for r in rows for s in r.steps if s.label == label]
        forecast[label] = _mean([r for r, _ in have], [v for _, v in have])
    timing: dict[int, Mean] = {}
    for k in sorted({k for r in rows for k in r.timing}):
        have_t = [(r, r.timing[k]) for r in rows if r.timing.get(k) is not None]
        if have_t:
            timing[k] = _mean(
                [r for r, _ in have_t], [float(v) for _, v in have_t if v is not None], k
            )
    ex = [(r, r.execution) for r in rows if r.execution is not None]
    return Group(
        tag,
        value,
        len(rows),
        _mean(rows, [r.total for r in rows]),
        forecast,
        timing,
        _mean([r for r, _ in ex], [float(v) for _, v in ex if v is not None], 1) if ex else None,
        sum(r.falsifier_fired is not None for r in rows),
    )


def attribute(rows: Sequence[Row], cfg: AttributionConfig) -> tuple[list[Group], dict[str, int]]:
    """(groups with at least `min_group_n` rows, tag -> number of groups held back as too
    small). The overall group (tag `all`) obeys the same floor."""
    groups: list[Group] = []
    held: dict[str, int] = defaultdict(int)
    views: dict[str, Callable[[Prediction], str]] = {"all": lambda _p: "all", **tags(cfg)}
    for name, fn in views.items():
        by: dict[str, list[Row]] = defaultdict(list)
        for r in rows:
            by[fn(r.pred)].append(r)
        for value in sorted(by):
            if len(by[value]) >= cfg.min_group_n:
                groups.append(summarise(name, value, by[value]))
            else:
                held[name] += 1
    return groups, dict(held)


@dataclass(frozen=True)
class Hotspot:
    """A group and forecast part whose mean is large against its standard error."""

    tag: str
    value: str
    part: str
    n: int
    mean: float
    t: float


def hotspots(groups: Sequence[Group], cfg: AttributionConfig) -> list[Hotspot]:
    """The largest |mean / se| parts, market excluded (the market part is not the pick's
    doing). Questions for the researcher, not findings."""
    found = [
        Hotspot(g.tag, g.value, label, m.n, m.mean, m.mean / m.se)
        for g in groups
        for label, m in g.forecast.items()
        if label != MARKET and m.se and m.n >= cfg.min_group_n and math.isfinite(m.mean / m.se)
    ]
    found.sort(key=lambda h: -abs(h.t))
    return found[: cfg.hotspots_n]
