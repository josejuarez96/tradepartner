"""Built-in event conditions, each a pure function of the point-in-time panel.

A condition returns a Boolean series aligned with `Ctx.p` (one value per stock-day):
true, false, or null when its inputs do not exist yet (short history, no fact). A null
never triggers an event and never counts as "failing" a condition either.

No look-ahead: price conditions read the bar of the day and earlier; Form 4 rows and
statement facts count only once their `known_at` is at or before that day's close.
Windows count **bars** (a name's own trading rows), not calendar days.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import Any, Protocol

import polars as pl

from tradepartner.store.asof import form4_original_expr
from tradepartner.store.statement_derivation import DerivedFact, QuarterBook, ReportedFact

_REQ: Any = object()  # marks a required parameter


@dataclass(frozen=True)
class Ctx:
    """What a condition may read. `p` has `rid, security_id, si, close, rclose, volume, cl`
    (`cl`: the day's UTC close), sorted by `security_id, si`; `cal` has `si, cl`."""

    p: pl.DataFrame
    cal: pl.DataFrame
    spy_id: str | None
    ciks: pl.DataFrame  # security_id, cik
    f4: pl.DataFrame | None = None
    facts: pl.DataFrame | None = None
    price_windows: PriceWindows | None = None


class PriceWindows(Protocol):
    """An in-memory event-vintage price evaluator, aligned to the panel."""

    def evaluate(self, name: str, n: int, side: str, threshold: float = 0.0) -> pl.Series:
        """Return a nullable Boolean flag per panel row."""

    def rel_volume(self, n: int) -> pl.Series:
        """Return each row's volume over its `n` prior bars' mean, on one split basis."""


@dataclass(frozen=True)
class Cond:
    params: Mapping[str, Any]
    build: Callable[[Ctx, Mapping[str, Any]], pl.Series]
    needs: tuple[str, ...] = field(default=())


def _over(e: pl.Expr) -> pl.Expr:
    return e.over("security_id")


def _series(ctx: Ctx, e: pl.Expr) -> pl.Series:
    return ctx.p.select(e.alias("f")).to_series()


def _side(x: pl.Expr, y: pl.Expr, side: str) -> pl.Expr:
    return x < y if side == "below" else x > y


def _sma(n: int) -> pl.Expr:
    return _over(pl.col("close").rolling_mean(n, min_samples=n))


def _price_vs_sma(ctx: Ctx, a: Mapping[str, Any]) -> pl.Series:
    if ctx.price_windows is not None:
        return ctx.price_windows.evaluate("price_vs_sma", a["n"], a["side"])
    return _series(ctx, _side(pl.col("close"), _sma(a["n"]), a["side"]))


def _ret(ctx: Ctx, a: Mapping[str, Any]) -> pl.Series:
    if ctx.price_windows is not None:
        return ctx.price_windows.evaluate("return", a["n"], a["side"], a["threshold"])
    r = pl.col("close") / _over(pl.col("close").shift(a["n"])) - 1
    return _series(ctx, _side(r, pl.lit(a["threshold"]), a["side"]))


def _extreme(ctx: Ctx, a: Mapping[str, Any]) -> pl.Series:
    if ctx.price_windows is not None:
        return ctx.price_windows.evaluate("new_extreme", a["n"], a["side"])
    hi = a["side"] == "high"
    roll = pl.col("close").rolling_max if hi else pl.col("close").rolling_min
    ref = _over(roll(a["n"], min_samples=a["n"]))
    return _series(ctx, pl.col("close") >= ref if hi else pl.col("close") <= ref)


def _rel_volume(ctx: Ctx, a: Mapping[str, Any]) -> pl.Series:
    # the mean of the n bars before today, so today's volume is not in its own base; the
    # engine's windows put the base on the split basis known at each event (#3869)
    if ctx.price_windows is not None:
        ratio = ctx.price_windows.rel_volume(a["n"])
        return ratio >= float(a["multiple"])
    prior = _over(
        pl.col("volume").cast(pl.Float64).rolling_mean(a["n"], min_samples=a["n"]).shift(1)
    )
    return _series(ctx, pl.col("volume") >= prior * a["multiple"])


def _spy_vs_sma(ctx: Ctx, a: Mapping[str, Any]) -> pl.Series:
    if ctx.spy_id is None:
        raise ValueError("the market filter needs the SPY benchmark in the store")
    if ctx.price_windows is not None:
        flags = ctx.price_windows.evaluate("price_vs_sma", a["n"], a["side"])
        spy = (
            ctx.p.with_columns(flags.alias("f"))
            .filter(pl.col("security_id") == ctx.spy_id)
            .select("si", "f")
        )
        return ctx.p.select("si").join(spy, on="si", how="left")["f"]
    spy = ctx.p.filter(pl.col("security_id") == ctx.spy_id).select(
        "si", _side(pl.col("close"), _sma(a["n"]), a["side"]).alias("f")
    )
    out: pl.Series = ctx.p.select("si").join(spy, on="si", how="left")["f"]
    return out


def _spy_return(ctx: Ctx, a: Mapping[str, Any]) -> pl.Series:
    """SPY's event-vintage return, aligned with every stock on that session."""
    if ctx.spy_id is None:
        raise ValueError("the market filter needs the SPY benchmark in the store")
    flags = _ret(ctx, a)
    spy = ctx.p.with_columns(flags.alias("f")).filter(pl.col("security_id") == ctx.spy_id)
    return ctx.p.select("si").join(spy.select("si", "f"), on="si", how="left")["f"]


def _raw_crossings(ctx: Ctx, a: Mapping[str, Any]) -> pl.DataFrame:
    """Per row: (security_id, si, raw), `raw` an eligible downward crossing before spacing
    (None where the window is not yet known). Event-vintage prices only."""
    above = _ret(ctx, {"n": a["n"], "threshold": a["threshold"], "side": "above"})
    p = ctx.p.select("security_id", "si", "rclose", "dv20").with_columns(above.alias("above"))
    p = p.with_columns(
        pl.col("above").shift(1).over("security_id").alias("prior_above"),
        (pl.col("si") - pl.col("si").shift(a["n"]).over("security_id") == a["n"]).alias(
            "exact_window"
        ),
    ).with_columns(pl.col("exact_window").shift(1).over("security_id").alias("prior_exact"))
    eligible = (
        pl.col("rclose").is_not_null()
        & (pl.col("rclose") >= a["min_price"])
        & pl.col("dv20").is_not_null()
        & (pl.col("dv20") >= a["min_median_dollar_volume"])
    )
    crossing = ~pl.col("above") & pl.col("prior_above") & pl.col("exact_window")
    raw = (
        pl.when(pl.col("above").is_null() | pl.col("prior_above").is_null())
        .then(None)
        .otherwise(crossing & pl.col("prior_exact") & eligible)
    )
    return p.select("security_id", "si", raw.alias("raw"))


def _first_crossing_return(ctx: Ctx, a: Mapping[str, Any]) -> pl.Series:
    """First downward threshold crossing, with greedy spacing after event-day eligibility.

    Price windows use only each event's price vintage. The scan sees each name in
    session order and remembers only earlier eligible crossings.
    """
    out: list[bool | None] = []
    last_sid: str | None = None
    last_si = -(10**9)
    for sid, si, raw in _raw_crossings(ctx, a).iter_rows():
        if sid != last_sid:
            last_sid, last_si = sid, -(10**9)
        if raw is None:
            out.append(None)
            continue
        hit = bool(raw and si - last_si > a["spacing"])
        out.append(hit)
        if hit:
            last_si = si
    return pl.Series("f", out, dtype=pl.Boolean)


def unsynced_crossing_names(
    ctx: Ctx, a: Mapping[str, Any], horizon: int = 0, only: set[str] | None = None
) -> list[str]:
    """Names whose greedy crossing scan may depend on bars before the panel's first session.

    A scan is independent of earlier history once a raw crossing follows more than
    `spacing` sessions of none: that crossing is accepted whatever came before. Each name's
    first rows cannot show a crossing (the return window and the 20-bar liquidity window
    are not yet full), yet a full read would see one there, so the name is anchored at its
    row `max(n + 1, 19)`. A name whose first raw crossing is within `spacing` of that
    anchor, with no such gap afterwards, is unsynced. It matters only when that unbroken
    chain reaches a crossing within `horizon` sessions of the panel's last session (0 for
    the event on the day itself, the memory length for `had_event`); `only` limits the check to the
    names the screen can list. An earlier chain
    ends before it can touch the day. A bounded read must widen for such a name."""
    if ctx.p.is_empty():
        return []
    warm = max(int(a["n"]) + 1, 19)
    anchors = {
        str(sid): sorted(sis)[min(warm, len(sis) - 1)]
        for sid, sis in ctx.p.group_by("security_id").agg(pl.col("si")).iter_rows()
    }
    last_si = int(ctx.p["si"].max())  # type: ignore[arg-type]
    raw = _raw_crossings(ctx, a).filter(pl.col("raw"))
    out: list[str] = []
    for sid, sis in raw.group_by("security_id", maintain_order=True).agg(pl.col("si")).iter_rows():
        if only is not None and str(sid) not in only:
            continue
        anchor = anchors[str(sid)]
        # an unseen crossing may sit before the anchor; one seen there (a shorter liquidity
        # window) is not the full read's, so only crossings after it count
        marks = [anchor, *sorted(x for x in sis if x > anchor)]
        if (
            all(b - x <= a["spacing"] for x, b in pairwise(marks))
            and marks[-1] >= last_si - horizon
        ):
            out.append(str(sid))
    return out


def _had_event(ctx: Ctx, a: Mapping[str, Any]) -> pl.Series:
    """Whether this name had the configured f-14 event in the last `n` SPY sessions.

    The current session is included. Crossing and market flags reuse the same
    event-vintage functions as f-14; the latest event session is carried forward
    only within its own security.
    """
    crossing = _first_crossing_return(
        ctx,
        {
            "n": a["crossing_n"],
            "threshold": a["threshold"],
            "spacing": a["spacing"],
            "min_price": a["min_price"],
            "min_median_dollar_volume": a["min_median_dollar_volume"],
        },
    )
    market = _spy_return(
        ctx, {"n": a["crossing_n"], "threshold": a["market_threshold"], "side": "above"}
    )
    hit = crossing.fill_null(False) & market.fill_null(False)
    p = ctx.p.select("security_id", "si").with_columns(hit.alias("hit"))
    last = (
        pl.when(pl.col("hit")).then(pl.col("si")).otherwise(None).forward_fill().over("security_id")
    )
    within = (pl.col("si") - last) <= a["n"]
    known = crossing.is_not_null() & market.is_not_null()
    return p.select(pl.when(within).then(True).when(known).then(False).otherwise(None).alias("f"))[
        "f"
    ]


def _aligned(ctx: Ctx, found: pl.DataFrame, col: str) -> pl.Series:
    """`found` (rid, <col>) back in `ctx.p` row order."""
    out: pl.Series = ctx.p.select("rid").join(found, on="rid", how="left")[col]
    return out


def _cum_at(ctx: Ctx, flow: pl.DataFrame, offset: int) -> pl.DataFrame:
    keys = ctx.p.select("rid", "security_id", (pl.col("si") - offset).alias("q")).sort("q")
    got = keys.join_asof(
        flow.sort("asi"),
        left_on="q",
        right_on="asi",
        by="security_id",
        strategy="backward",
        check_sortedness=False,
    )
    return got.select("rid", pl.col("cum").fill_null(0.0).alias(f"cum{offset}"))


def _insider(ctx: Ctx, a: Mapping[str, Any]) -> pl.Series:
    """Net open-market buying (code P) minus selling (code S) in shares over `n` sessions.

    A filing is counted from the first session whose close is at or after its
    `known_at`, so it never triggers an event on or before the day it became known.
    """
    f4 = ctx.f4
    if f4 is None:
        raise ValueError("Form 4 rows were not loaded")
    # A joint transaction is stored once per reporting owner (same accession and line, same
    # shares): count it once.
    keys = [k for k in ("accession", "line_no") if k in f4.columns]
    once = f4.unique(subset=keys, keep="first", maintain_order=True) if len(keys) == 2 else f4
    rows = (
        once.filter(
            pl.col("transaction_code").is_in(["P", "S"])
            & form4_original_expr()  # originals, not 4/A copies
        )
        .select(
            pl.col("issuer_cik").alias("cik"),
            pl.when(pl.col("transaction_code") == "P")
            .then(pl.col("shares").cast(pl.Float64))
            .otherwise(-pl.col("shares").cast(pl.Float64))
            .alias("signed"),
            pl.col("known_at").dt.convert_time_zone("UTC").dt.cast_time_unit("us").alias("ka"),
        )
        .join(ctx.ciks, on="cik")
        # A filing known before the panel's first close has no session to count from (a forward
        # as-of would pin it to the first one and fake a fresh purchase); it is old, drop it.
        .filter(pl.col("ka") >= ctx.cal["cl"].min())
        .sort("ka")
        .join_asof(
            ctx.cal.select("cl", pl.col("si").alias("asi")),
            left_on="ka",
            right_on="cl",
            strategy="forward",
        )
        .drop_nulls("asi")
    )
    flow = (
        rows.group_by("security_id", "asi")
        .agg(pl.col("signed").sum().alias("net"))
        .sort("security_id", "asi")
        .with_columns(pl.col("net").cum_sum().over("security_id").alias("cum"))
    )
    now = _cum_at(ctx, flow, 0)
    before = _cum_at(ctx, flow, a["n"])
    net = now.join(before, on="rid").select(
        "rid", (pl.col("cum0") - pl.col(f"cum{a['n']}")).alias("net")
    )
    s = _aligned(ctx, net, "net")
    out: pl.Series = (s > a["min_shares"]) if a["side"] == "buy" else (s < -a["min_shares"])
    return out


def _yoy(cur: DerivedFact, prior: DerivedFact) -> tuple[datetime, float | None]:
    """`(ka, g)` of one quarter against the same quarter a year before."""
    assert cur.value is not None and prior.value is not None
    g = cur.value / prior.value - 1 if cur.value > 0 and prior.value > 0 else None
    return max(cur.known_at, prior.known_at), g


def _quarter_growth(facts: pl.DataFrame, fact: str) -> pl.DataFrame:
    """`security_id, at, g, ka`: from each moment `at` a security's facts of `fact`
    change, the year-over-year growth of its latest discrete quarter (#3914) as known
    then (`ka`: the latest `known_at` of the two quarters' inputs, UTC).

    The quarters are re-derived at every `known_at` from only the facts known by then
    (`QuarterBook`), so a fact known later never changes what an earlier moment sees:
    a later reported three-month figure replaces a subtraction only from its own
    `known_at` on. As before, the latest report is the pair with the latest `ka`, a
    pair is the same quarter's end 355-375 days earlier (the earliest-known one if
    several), and quarters that cannot be derived are left out.
    """
    out: dict[str, list[Any]] = {"security_id": [], "at": [], "g": [], "ka": []}
    own = facts.filter(pl.col("fact_name") == fact)
    cols = ("value", "period_start", "period_end", "period_days", "known_at", "xbrl_tag")
    for (sid,), part in own.partition_by("security_id", as_dict=True).items():
        by_known: dict[datetime, list[ReportedFact]] = {}
        for r in part.select(*cols).iter_rows():
            by_known.setdefault(r[4], []).append(ReportedFact(fact, *r))
        book = QuarterBook()
        pairs: dict[date, tuple[datetime, float | None]] = {}
        last: tuple[datetime | None, float | None] | None = None
        for at in sorted(by_known):
            changed = book.add(by_known[at])
            known = {e: q for e, q in book.quarters.items() if q.value is not None}
            redo = changed | {e + timedelta(days=d) for e in changed for d in range(355, 376)}
            for end in redo & known.keys():
                found = [
                    _yoy(known[end], known[end - timedelta(days=d)])
                    for d in range(355, 376)
                    if end - timedelta(days=d) in known
                ]
                if found:
                    pairs[end] = min(found, key=lambda f: f[0])
                else:
                    pairs.pop(end, None)
            for end in changed - known.keys():
                pairs.pop(end, None)
            # no pair left (a quarter turned underivable): withdraw the growth from now on
            best = pairs[max(pairs, key=lambda e: (pairs[e][0], e))] if pairs else (None, None)
            if best != last and (last is not None or best[0] is not None):
                out["security_id"].append(sid)
                out["at"].append(at)
                out["ka"].append(best[0])
                out["g"].append(best[1])
                last = best
    ts = pl.Datetime("us", "UTC")
    return pl.DataFrame(
        out,
        schema={"security_id": facts.schema["security_id"], "at": ts, "g": pl.Float64, "ka": ts},
    )


def fundamental_yoy_asof(ctx: Ctx, fact: str, period: str, max_age_days: int) -> pl.DataFrame:
    """Year-over-year change of a stored fact from the latest report known by each row's
    close, as `rid, g, ka` in `ctx.p` row order (`ka`: that report's `known_at`, UTC).

    `period` "quarter" compares discrete fiscal quarters re-derived as of every moment
    a fact arrives (#3914, `_quarter_growth`); "year" reported annual figures (350-380
    days), as stored. Either way a row sees only what was known by its close.

    `g` and `ka` are null when no report is known by then, the report is older than
    `max_age_days`, or either side of the ratio is not positive.
    """
    facts = ctx.facts
    if facts is None:
        raise ValueError("statement facts were not loaded")
    if period == "quarter":
        g = _quarter_growth(facts, fact).sort("at")
    else:
        v = facts.filter(
            (pl.col("fact_name") == fact) & pl.col("period_days").is_between(350, 380)
        ).select(
            "security_id", "period_end", "value", "known_at"
        )  # non-positive reports stay: the latest report must win even when growth is undefined
        prev = v.select(
            "security_id",
            (pl.col("period_end") + pl.duration(days=365)).alias("period_end"),
            pl.col("value").alias("pv"),
            pl.col("known_at").alias("pk"),
        )
        g = (
            v.join(prev, on="security_id", suffix="_p")
            .filter((pl.col("period_end") - pl.col("period_end_p")).dt.total_days().abs() <= 10)
            .select(
                "security_id",
                "period_end",
                pl.when((pl.col("value") > 0) & (pl.col("pv") > 0))
                .then(pl.col("value") / pl.col("pv") - 1)
                .alias("g"),  # null (unknown) when either side is not positive
                pl.max_horizontal("known_at", "pk")
                .dt.convert_time_zone("UTC")
                .dt.cast_time_unit("us")
                .alias("ka"),
            )
            .sort("ka")
            .unique(["security_id", "period_end"], keep="first", maintain_order=True)
            .sort("ka")
            .select("security_id", pl.col("ka").alias("at"), "g", "ka")
        )
    keys = ctx.p.select("rid", "security_id", "cl").sort("cl")
    got = keys.join_asof(
        g,
        left_on="cl",
        right_on="at",
        by="security_id",
        strategy="backward",
        check_sortedness=False,
    )
    fresh = (pl.col("cl") - pl.col("ka")).dt.total_days() <= max_age_days
    got = got.with_columns(
        pl.when(fresh).then(pl.col("g")).alias("g"),
        pl.when(fresh).then(pl.col("ka")).alias("ka"),
    )
    out: pl.DataFrame = ctx.p.select("rid").join(got.select("rid", "g", "ka"), on="rid", how="left")
    return out


def _fundamental(ctx: Ctx, a: Mapping[str, Any]) -> pl.Series:
    """Year-over-year change of a stored fact, from the latest report known by the day."""
    s = fundamental_yoy_asof(ctx, a["fact"], a["period"], a["max_age_days"])["g"]
    out: pl.Series = s < a["threshold"] if a["side"] == "below" else s > a["threshold"]
    return out


_SIDE = ("below", "above")
CONDITIONS: dict[str, Cond] = {
    "price_vs_sma": Cond({"n": _REQ, "side": _SIDE}, _price_vs_sma),
    "return": Cond({"n": _REQ, "threshold": _REQ, "side": _SIDE}, _ret),
    "new_extreme": Cond({"n": _REQ, "side": ("high", "low")}, _extreme),
    "rel_volume": Cond({"n": 20, "multiple": _REQ}, _rel_volume),
    "spy_vs_sma": Cond({"n": _REQ, "side": _SIDE}, _spy_vs_sma),
    "spy_return": Cond({"n": _REQ, "threshold": _REQ, "side": _SIDE}, _spy_return),
    "first_crossing_return": Cond(
        {
            "n": _REQ,
            "threshold": _REQ,
            "spacing": _REQ,
            "min_price": _REQ,
            "min_median_dollar_volume": _REQ,
        },
        _first_crossing_return,
    ),
    "had_event": Cond(
        {
            "source": ("f-14",),
            "n": _REQ,
            "crossing_n": _REQ,
            "threshold": _REQ,
            "spacing": _REQ,
            "market_threshold": _REQ,
            "min_price": _REQ,
            "min_median_dollar_volume": _REQ,
        },
        _had_event,
    ),
    "insider_net": Cond(
        {"n": _REQ, "side": ("buy", "sell"), "min_shares": 0.0}, _insider, needs=("f4",)
    ),
    "fundamental_yoy": Cond(
        {
            "fact": _REQ,
            "threshold": _REQ,
            "side": _SIDE,
            "period": ("quarter", "year"),
            "max_age_days": 200,
        },
        _fundamental,
        needs=("facts",),
    ),
}


def validate_condition(name: Any, given: dict[str, Any], where: str) -> dict[str, Any]:
    """The condition's parameters with defaults filled in; `ValueError` on a bad one.

    A tuple default is a choice list: its first entry is the default only when the
    parameter is optional, otherwise the key is required and must be one of them.
    """
    if name not in CONDITIONS:
        raise ValueError(f"{where}: unknown condition {name!r}; known: {sorted(CONDITIONS)}")
    spec = CONDITIONS[name].params
    extra = set(given) - set(spec)
    if extra:
        raise ValueError(f"{where}/{name}: unknown parameters {sorted(extra)}")
    out: dict[str, Any] = {}
    for key, default in spec.items():
        if key not in given:
            if default is _REQ or isinstance(default, tuple):
                raise ValueError(f"{where}/{name}: `{key}` is required")
            out[key] = default
            continue
        v = given[key]
        if isinstance(default, tuple) and v not in default:
            raise ValueError(f"{where}/{name}: `{key}` must be one of {list(default)}")
        if key in ("n", "crossing_n", "spacing", "max_age_days") and (
            not isinstance(v, int) or v < 1
        ):
            raise ValueError(f"{where}/{name}: `{key}` must be a positive whole number")
        out[key] = v
    return out
