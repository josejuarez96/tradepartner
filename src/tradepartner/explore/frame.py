"""Event frames: one plain parquet row per event, features as of its close, outcomes after it.

`explore frame <spec>` takes the same TOML as `explore run` (event conditions, universe,
horizons; a comparison or outcome kind is ignored) and writes the observation dataset the
rest of the engine reads (#3784 PR 8). Any library reads the file with no TradePartner code.

Rules, stated once (the manifest prints them):
* The read limit, the as-of classification of each event and the valuation of delisted
  exits are the explore engine's own (`explore.engine`, #3827): event selection and every
  feature are as of the event's close; an exit after a delisted name's last bar is valued
  from everything known by the read limit, as a holder bears it.
* Price features use bars up to and including the event day. Form 4 and statement-fact
  features count only rows whose `known_at` is at or before the event's close (an
  after-close filing belongs to the next session); the latest `known_at` each source
  contributed is a column (`f4_known_at_max`, `facts_known_at_max`), so a reader can check it
  is not after `event_known_at`. A Form 4 count before the table's first `known_at` is
  null, not zero.
* Label intervals start at the next session's open (`label_start`), strictly after
  `event_known_at`, and end at the exit session's close (`label_end`).
* `indep_h<h>` marks the events that remain when each name keeps only events whose
  windows do not overlap, and `block_h<h>` is the cluster (a block of `max(h, 21)`
  sessions) a robust interval should group by, so every grouped count can report
  `n_independent` and an honest interval.
* Prices are read as of the end of the window, not as of each event day (the engine's
  caveat): a bar revised later shows its revised value in every earlier feature.

The file is a cache, never a source of truth: the fingerprint names the spec, the code
version, the read limit, the config it used and the store's data vintage.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import polars as pl

from tradepartner.calendar import all_sessions, next_session, session_close, session_open
from tradepartner.config import Settings
from tradepartner.discovery.records import findings_path
from tradepartner.explore import stats
from tradepartner.explore.conditions import Ctx, fundamental_yoy_asof
from tradepartner.explore.engine import (
    BLOCK_MIN,
    _cut,
    _ExitValues,
    _stops_frame,
    classes_as_of_event,
    eligibility,
    event_flags,
    jump_note,
    load,
    read_limit,
    valued_outcome,
)
from tradepartner.explore.spec import Question, QuestionError
from tradepartner.store import jump_guard, registry
from tradepartner.store.asof import form4_original_expr

FRAME_VERSION = "frame_v1"
ERA_OUTSIDE = "outside_eras"
PRICE_RETURN_BARS = (5, 20, 63, 252)
# (column, fact, period, newest report accepted, in days)
FACT_FEATURES: tuple[tuple[str, str, str, int], ...] = (
    ("revenue_yoy_q", "revenue", "quarter", 200),
    ("gross_profit_yoy_q", "gross_profit", "quarter", 200),
    ("ocf_yoy_y", "operating_cash_flow", "year", 400),
)
_EPOCH = datetime(1900, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Frame:
    """A built frame: the rows, its fingerprint and the manifest that describes it."""

    name: str
    frame: pl.DataFrame
    fingerprint: str
    manifest: dict[str, object]


def frame_dir(store_path: str | Path) -> Path:
    """Frames live in `discovery/frames/` beside the store file, never inside the store."""
    return findings_path(store_path).parent / "frames"


def spec_sha256(q: Question, settings: Settings) -> str:
    """sha256 of what the frame measures: the event, the universe and the horizons.

    A comparison, an outcome kind, the name and the registration fields change no row, so
    they are left out; the delisting policy changes the outcomes, so it is in.
    """
    bare = replace(q, comparison_kind=None, comparison=(), outcome="forward_return")
    return bare.fingerprint(
        None,
        settings.explore.delisting_failure_return,
        jump_guard.identity(settings.jump_guard),
    )


def _code_sha256() -> str:
    """sha256 of the sources whose change can change a row: this module and the engine,
    conditions and as-of readers it reuses, so no hand-bumped version can go stale."""
    import inspect

    from tradepartner.explore import conditions, engine
    from tradepartner.explore import stats as stats_mod
    from tradepartner.store import asof, classify, statement_derivation
    from tradepartner.store import jump_guard as jump_guard_mod

    mods = (
        sys.modules[__name__],
        engine,
        conditions,
        stats_mod,
        asof,
        classify,
        statement_derivation,  # the fact features' quarters (#3914)
        jump_guard_mod,  # the research exclusion list (#4169)
    )
    return hashlib.sha256("".join(inspect.getsource(m) for m in mods).encode()).hexdigest()


def _fingerprint(
    spec: str,
    settings: Settings,
    cut: date,
    vintage: datetime | None,
    f4_vintage: datetime | None,
) -> str:
    cfg = settings.explore
    body = {
        "code": _code_sha256(),
        "form4_ingested": None if f4_vintage is None else f4_vintage.astimezone(UTC).isoformat(),
        "form4_reads": [
            str(settings.events.form4_min_transaction_date),
            settings.events.form4_after_acceptance_days,
        ],
        "adjust": json.loads(settings.adjust.model_dump_json()),
        "jump_guard": jump_guard.identity(settings.jump_guard),
        "frame_version": FRAME_VERSION,
        "spec": spec,
        "read_cut": cut.isoformat(),
        "store_vintage": None if vintage is None else vintage.astimezone(UTC).isoformat(),
        "insider_sessions": cfg.frame_insider_sessions,
        "drop_fraction": cfg.frame_drop_fraction,
        "eras": [[a.isoformat(), b.isoformat()] for a, b in cfg.eras],
        "facts": [list(f) for f in FACT_FEATURES],
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _price_features(
    p: pl.DataFrame, spy_id: str | None, rel_volume: pl.Series | None = None
) -> pl.DataFrame:
    """`rid` and the price features of every panel row, from bars up to that row's day.

    `rel_volume`, one value per row of `p` in `p`'s order, is the engine's event-vintage
    ratio (volume on the split basis known at each row's close, #3869); without it the
    ratio is read from `p`'s raw volume."""

    def over(e: pl.Expr) -> pl.Expr:
        return e.over("security_id")

    c = pl.col("close")
    vol = pl.col("volume").cast(pl.Float64)
    lr = (c / over(c.shift(1))).log()
    out = p.select(
        "rid",
        "security_id",
        "si",
        *((c / over(c.shift(n)) - 1).alias(f"r{n}") for n in PRICE_RETURN_BARS),
        over(lr.rolling_std(63, min_samples=63)).alias("vol63"),
        (c / over(c.rolling_max(252, min_samples=252)) - 1).alias("draw252"),
        (
            pl.lit(rel_volume)
            if rel_volume is not None
            else vol / over(vol.rolling_mean(20, min_samples=20).shift(1))
        ).alias("rel_volume"),
        pl.when(pl.col("rclose") > 0).then(pl.col("rclose").log()).alias("log_price"),
        pl.when(pl.col("dv20") > 0).then(pl.col("dv20").log()).alias("log_dollar_volume"),
    )
    if spy_id is None:
        return out.with_columns(
            pl.lit(None, dtype=pl.Float64).alias("spy_r63"),
            pl.lit(None, dtype=pl.Float64).alias("spy_vol63"),
        )
    spy = out.filter(pl.col("security_id") == spy_id).select(
        "si", pl.col("r63").alias("spy_r63"), pl.col("vol63").alias("spy_vol63")
    )
    return out.join(spy, on="si", how="left")


def _form4_features(
    f4: pl.DataFrame, ciks: pl.DataFrame, ev: pl.DataFrame, cal: pl.DataFrame, sessions: int
) -> pl.DataFrame:
    """Open-market buys (P) and sells (S) known in the `sessions` sessions up to each
    event's close, as `rid`, the `ins_*` features and `f4_known_at_max`.

    A filing counts from the first close at or after its `known_at`, never before: the
    window is `(close of session si - sessions, close of the event day]` on `known_at`.
    Original filings only (a 4/A copy is not a second purchase). A joint filing is stored
    once per reporting owner, so values and sizes count one row per (accession, line) while
    the number of filers and the role flags see every owner. Before the table's first
    `known_at` nothing is known, so the features are null, not zero.
    """
    if f4.is_empty():
        first: datetime | None = None
    else:
        first = f4["known_at"].min()  # type: ignore[assignment]
    # the window's start comes from the full trading calendar, not the panel's clipped one,
    # so an event near the panel's first session still sees only `sessions` sessions back
    days = all_sessions()
    where = {d: i for i, d in enumerate(days)}
    starts = {
        d: session_close(days[where[d] - sessions]) if where[d] >= sessions else None
        for d in ev["session"].unique().to_list()
    }
    win = ev.select("rid", "security_id", "cl", "session").with_columns(
        pl.col("session")
        .replace_strict(starts, default=None, return_dtype=pl.Datetime("us", "UTC"))
        .alias("lo")
    )
    rows = (
        f4.filter(pl.col("transaction_code").is_in(["P", "S"]) & form4_original_expr())
        .select(
            pl.col("issuer_cik").alias("cik"),
            pl.col("transaction_code").alias("side"),
            "accession",
            "filer_cik",
            "line_no",
            "is_director",
            "is_officer",
            "is_ten_percent_owner",
            pl.col("shares").cast(pl.Float64).alias("shares"),
            pl.col("price").cast(pl.Float64).alias("price"),
            pl.col("shares_owned_after").cast(pl.Float64).alias("owned"),
            pl.col("known_at").dt.convert_time_zone("UTC").dt.cast_time_unit("us").alias("ka"),
        )
        .join(ciks, on="cik")
    )
    # a range join: only the filings inside each event's window are paired with it, never a
    # name's whole filing history
    hit = (
        win.with_columns(pl.col("lo").fill_null(_EPOCH))
        .lazy()
        .join_where(
            rows.lazy().rename({"security_id": "sid_f4"}),
            pl.col("security_id") == pl.col("sid_f4"),
            pl.col("ka") > pl.col("lo"),
            pl.col("ka") <= pl.col("cl"),
        )
        .drop("sid_f4")
        .collect()
    )
    once = hit.sort("filer_cik").unique(
        subset=["rid", "side", "accession", "line_no"], keep="first", maintain_order=True
    )
    owners = hit.group_by("rid", "side").agg(
        pl.col("filer_cik").n_unique().alias("filers"),
        pl.col("is_director").any().alias("director"),
        pl.col("is_officer").any().alias("officer"),
        pl.col("is_ten_percent_owner").any().alias("ten_pct"),
        pl.col("ka").max().alias("last_ka"),
    )
    sizes = once.group_by("rid", "side").agg(
        # an unpriced transaction makes the total unknown, never a smaller measured one
        pl.when(pl.col("price").is_null().any())
        .then(None)
        .otherwise((pl.col("shares") * pl.col("price")).sum())
        .alias("value"),
        pl.when(pl.col("owned") > 0)
        .then(pl.col("shares") / pl.col("owned"))
        .max()
        .alias("holdings_ratio"),
    )
    both = owners.join(sizes, on=["rid", "side"])
    base = ev.select("rid", "cl")
    for side, name in (("P", "buy"), ("S", "sell")):
        part = both.filter(pl.col("side") == side).drop("side")
        part = part.rename({c: f"ins_{name}_{c}" for c in part.columns if c != "rid"})
        base = base.join(part, on="rid", how="left")
    # known only when the whole window lies inside the table's coverage
    known = (pl.col("lo") >= first).fill_null(False) if first is not None else pl.lit(False)
    base = base.join(win.select("rid", "lo"), on="rid", how="left")

    def zero(col: str, dtype: Any) -> pl.Expr:
        # a covered event with no filing is a real zero; an uncovered one is unknown
        return pl.when(known).then(pl.col(col).fill_null(0).cast(dtype)).alias(col)

    def total(col: str, filers: str) -> pl.Expr:
        # no filing in a covered window is a real zero; an unpriced filing leaves it unknown
        zero_if_none = pl.when(pl.col(filers).is_null()).then(0.0).otherwise(pl.col(col))
        return pl.when(known).then(zero_if_none).alias(col)

    def unless_unknown(col: str) -> pl.Expr:
        return pl.when(known).then(pl.col(col)).alias(col)

    def flag(col: str) -> pl.Expr:
        return pl.when(known).then(pl.col(col).fill_null(False).cast(pl.Int8)).alias(col)

    base = base.with_columns(
        zero("ins_buy_filers", pl.Int32),
        zero("ins_sell_filers", pl.Int32),
        total("ins_buy_value", "ins_buy_filers"),
        total("ins_sell_value", "ins_sell_filers"),
        unless_unknown("ins_buy_holdings_ratio"),
        flag("ins_buy_director"),
        flag("ins_buy_officer"),
        flag("ins_buy_ten_pct"),
        pl.when(known)
        .then(pl.max_horizontal("ins_buy_last_ka", "ins_sell_last_ka"))
        .alias("f4_known_at_max"),
        pl.when(known)
        .then((pl.col("cl") - pl.col("ins_buy_last_ka")).dt.total_seconds() / 86400.0)
        .alias("ins_buy_days_since"),
    )
    cols = [
        "rid",
        "ins_buy_filers",
        "ins_buy_value",
        "ins_buy_holdings_ratio",
        "ins_buy_days_since",
        "ins_buy_director",
        "ins_buy_officer",
        "ins_buy_ten_pct",
        "ins_sell_filers",
        "ins_sell_value",
        "f4_known_at_max",
    ]
    return base.select(cols)


def _fact_features(ev_p: pl.DataFrame, ctx: Ctx) -> pl.DataFrame:
    """`rid`, the fact features and `facts_known_at_max` for the event rows `ev_p`."""
    sub = Ctx(ev_p, ctx.cal, ctx.spy_id, ctx.ciks, None, ctx.facts)
    out = ev_p.select("rid")
    kas: list[str] = []
    for col, fact, period, age in FACT_FEATURES:
        got = fundamental_yoy_asof(sub, fact, period, age).rename({"g": col, "ka": f"ka_{col}"})
        out = out.join(got, on="rid", how="left")
        kas.append(f"ka_{col}")
    out = out.with_columns(pl.max_horizontal(*kas).alias("facts_known_at_max"))
    return out.drop(kas)


def _drop_flags(
    ev: pl.DataFrame, p: pl.DataFrame, h: int, max_si: int, fraction: float
) -> pl.DataFrame:
    """`rid, drop`: the lowest close in sessions `si+1 .. si+h` against the next open."""
    bars = p.select("security_id", "si", "open", "close")
    steps = pl.DataFrame({"k": list(range(1, h + 1))}, schema={"k": pl.Int32})
    e = ev.select("rid", "security_id", "si").join(steps, how="cross")
    e = e.with_columns((pl.col("si") + pl.col("k")).alias("bsi")).filter(pl.col("bsi") <= max_si)
    low = (
        e.join(
            bars.select("security_id", pl.col("si").alias("bsi"), "close"),
            on=["security_id", "bsi"],
        )
        .group_by("rid")
        .agg(pl.col("close").min().alias("low"))
    )
    entry = ev.select("rid", "security_id", (pl.col("si") + 1).alias("bsi")).join(
        bars.select("security_id", pl.col("si").alias("bsi"), pl.col("open").alias("eopen")),
        on=["security_id", "bsi"],
    )
    got = low.join(entry.select("rid", "eopen"), on="rid")
    return got.select("rid", (pl.col("low") / pl.col("eopen") - 1 <= -fraction).alias("drop"))


def _era_expr(eras: list[tuple[date, date]]) -> pl.Expr:
    expr: Any = None
    for lo, hi in eras:
        label = f"{lo.isoformat()}..{hi.isoformat()}"
        cond = pl.col("event_date").is_between(lo, hi)
        lit = pl.lit(label)
        expr = pl.when(cond).then(lit) if expr is None else expr.when(cond).then(lit)
    assert expr is not None
    out: pl.Expr = expr.otherwise(pl.lit(ERA_OUTSIDE)).alias("era")
    return out


def _event_id(security_id: str, day: date) -> str:
    return hashlib.sha256(f"{security_id}|{day.isoformat()}".encode()).hexdigest()[:16]


def build_frame(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    q: Question,
    now: datetime,
    release: Callable[[], None] | None = None,
) -> Frame:
    """Build `q`'s event frame from the store behind `conn` as of `now`, clipped at the
    read limit; writes nothing. `release` is called once every store read is done."""
    if not q.horizons:
        raise QuestionError("a frame needs at least one horizon")
    cfg = settings.explore
    edge = read_limit(conn, cfg.fence_date)
    cut = _cut(edge[0], now)
    t = session_close(cut)
    vintage = registry.data_vintage(conn, t, delisting_policy=cfg.delisting_failure_return)
    # the trial vintage leaves Form 4 out (a backfill moves no trial); a frame reads it
    f4_row = conn.execute(
        "SELECT max(ingested_at) FROM sec_form4_transactions WHERE known_at <= ?", [t]
    ).fetchone()
    f4_vintage: datetime | None = None if f4_row is None else f4_row[0]
    ld = load(
        conn,
        settings,
        q,
        t,
        cut,
        release,
        outcomes=True,
        extra_needs=frozenset({"f4", "facts", "rel_volume"}),
        revise_classes=True,
        jump_guard=True,
    )
    p, cal, spy_id, ctx = ld.p, ld.cal, ld.spy_id, ld.ctx
    assert ld.revisions is not None and ld.stop_reads is not None
    assert ctx.f4 is not None and ctx.facts is not None
    max_si = min(int(cal["si"].max()), int(p["si"].max()))  # type: ignore[arg-type]

    ev, _ = event_flags(ld, q)
    d = p.with_columns(ev.alias("ev")).filter(
        eligibility(q, ld.bench, ld.common_ids) & pl.col("ev")
    )
    if q.universe.end is not None:
        d = d.filter(pl.col("session") <= q.universe.end)
    typed = classes_as_of_event(d, ld.revisions)
    unclassified = 0
    if q.universe.common_only:
        unclassified = typed.filter(pl.col("stype").is_null()).height
        typed = typed.filter(pl.col("stype") == "common")
    d = typed.sort("security_id", "si")
    if d.is_empty():
        raise QuestionError("the spec selects no events before the read limit")

    assert ctx.price_windows is not None  # `rel_volume` in extra_needs builds them
    feats = _price_features(
        p.select("rid", "security_id", "si", "close", "rclose", "volume", "dv20"),
        spy_id,
        ctx.price_windows.rel_volume(20),
    )
    base = d.select(
        "rid",
        "security_id",
        "si",
        "cl",
        pl.col("session").alias("event_date"),
        pl.col("stype").alias("security_type"),
        (pl.col("sic") // 100).alias("sic2"),
    ).join(feats.drop("security_id", "si"), on="rid", how="left")
    ev_p = d.select("rid", "security_id", "cl", "si", "session")
    base = base.join(
        _form4_features(ctx.f4, ctx.ciks, ev_p, cal, cfg.frame_insider_sessions), on="rid"
    ).join(_fact_features(ev_p, ctx), on="rid")

    stops = _stops_frame(ld.stop_reads)
    values = _ExitValues(ld.stop_reads, settings)
    session_of = dict(zip(cal["si"].to_list(), cal["session"].to_list(), strict=True))
    out = base
    for h in sorted(set(q.horizons)):
        # #4169: an outcome window holding a listed bad price has no outcome at all
        clean = d.filter(pl.col("jsi").is_null() | (pl.col("jsi") - pl.col("si") > h))[
            "rid"
        ].to_list()

        def kept(frame: pl.DataFrame, clean: list[int] = clean) -> pl.DataFrame:
            return frame.filter(pl.col("rid").is_in(clean))

        ret = kept(
            valued_outcome(d, p, max_si, h, "forward_return", spy_id, stops, values, settings)
        )
        ex = kept(valued_outcome(d, p, max_si, h, "excess_spy", spy_id, stops, values, settings))
        vol = kept(valued_outcome(d, p, max_si, h, "vol_change", spy_id, stops, values, settings))
        dr = kept(_drop_flags(d, p, h, max_si, cfg.frame_drop_fraction))
        got = (
            ret.rename({"y": f"ret_h{h}"})
            .join(ex.select("rid", pl.col("y").alias(f"excess_spy_h{h}")), on="rid", how="left")
            .join(vol.select("rid", pl.col("y").alias(f"vol_change_h{h}")), on="rid", how="left")
            .join(dr, on="rid", how="left")
        )
        ret_y = pl.col(f"ret_h{h}")
        got = got.with_columns(
            pl.when(ret_y.is_not_null() & (ret_y <= -cfg.frame_drop_fraction))
            .then(True)
            .otherwise(pl.col("drop"))
            .alias(f"drop_h{h}"),
            pl.when(pl.col("dl"))
            .then(pl.lit("delisted"))
            .when(pl.col("nr"))
            .then(pl.lit("last_close"))
            .otherwise(pl.lit("bar"))
            .alias(f"exit_kind_h{h}"),
            pl.col("xsi").alias(f"_xsi_h{h}"),
        ).select(
            "rid",
            f"ret_h{h}",
            f"excess_spy_h{h}",
            f"vol_change_h{h}",
            f"drop_h{h}",
            f"exit_kind_h{h}",
            f"_xsi_h{h}",
        )
        # a window that cannot be read has no outcome at all, drop flag and exit included
        got = got.with_columns(
            pl.when(pl.col(f"ret_h{h}").is_null())
            .then(None)
            .otherwise(pl.col(f"drop_h{h}"))
            .alias(f"drop_h{h}"),
            pl.when(pl.col(f"ret_h{h}").is_null())
            .then(None)
            .otherwise(pl.col(f"exit_kind_h{h}"))
            .alias(f"exit_kind_h{h}"),
        )
        out = out.join(got, on="rid", how="left")
        out = out.with_columns(
            pl.col(f"_xsi_h{h}")
            .replace_strict(session_of, default=None, return_dtype=pl.Date)
            .alias(f"exit_session_h{h}"),
        ).drop(f"_xsi_h{h}")
        out = out.with_columns(
            pl.col(f"exit_session_h{h}")
            .map_elements(session_close, return_dtype=pl.Datetime("us", "UTC"), skip_nulls=True)
            .alias(f"label_end_h{h}")
        )
        sub = out.filter(pl.col(f"ret_h{h}").is_not_null())
        keep = stats.independent_flags(sub["si"].to_list(), sub["security_id"].to_list(), h)
        flags = pl.DataFrame(
            {"rid": sub["rid"], f"indep_h{h}": [int(k) for k in keep]},
            schema={"rid": pl.UInt32, f"indep_h{h}": pl.Int8},
        )
        out = out.join(flags, on="rid", how="left").with_columns(
            (pl.col("si") // max(h, BLOCK_MIN)).cast(pl.Int32).alias(f"block_h{h}")
        )

    nxt = {day: session_open(next_session(day)) for day in out["event_date"].unique().to_list()}
    spec = spec_sha256(q, settings)
    fp = _fingerprint(spec, settings, cut, vintage, f4_vintage)
    out = out.with_columns(
        pl.struct("security_id", "event_date")
        .map_elements(lambda r: _event_id(r["security_id"], r["event_date"]), return_dtype=pl.Utf8)
        .alias("event_id"),
        pl.col("cl").alias("event_known_at"),
        pl.col("event_date")
        .replace_strict(nxt, return_dtype=pl.Datetime("us", "UTC"))
        .alias("label_start"),
        _era_expr(cfg.eras),
        pl.lit(fp).alias("fingerprint"),
    )
    horizons = sorted(set(q.horizons))
    lead = ["event_id", "security_id", "event_date", "event_known_at", "era", "fingerprint"]
    feature_cols = (
        ["security_type", "sic2"]
        + [f"r{n}" for n in PRICE_RETURN_BARS]
        + [
            "vol63",
            "draw252",
            "rel_volume",
            "log_price",
            "log_dollar_volume",
            "spy_r63",
            "spy_vol63",
        ]
        + [
            "ins_buy_filers",
            "ins_buy_value",
            "ins_buy_holdings_ratio",
            "ins_buy_days_since",
            "ins_buy_director",
            "ins_buy_officer",
            "ins_buy_ten_pct",
            "ins_sell_filers",
            "ins_sell_value",
            "f4_known_at_max",
        ]
        + [c for c, *_ in FACT_FEATURES]
        + ["facts_known_at_max"]
    )
    label_cols = ["label_start"]
    for h in horizons:
        label_cols += [
            f"exit_session_h{h}",
            f"label_end_h{h}",
            f"exit_kind_h{h}",
            f"ret_h{h}",
            f"excess_spy_h{h}",
            f"vol_change_h{h}",
            f"drop_h{h}",
            f"indep_h{h}",
            f"block_h{h}",
        ]
    out = out.sort("event_date", "security_id").select(lead + feature_cols + label_cols)
    notes = _notes(edge, cut, values, unclassified, cfg.delisting_failure_return, ld.jump_months)
    manifest = _manifest(q, out, fp, spec, cut, edge, vintage, notes, horizons, settings)
    return Frame(q.name, out, fp, manifest)


def _notes(
    edge: tuple[date, str],
    cut: date,
    values: _ExitValues,
    unclassified: int,
    policy: str,
    jump_months: int,
) -> list[str]:
    notes = [f"{edge[1]} {edge[0]} sets the limit; reads stop at the close of {cut}"]
    notes.append(jump_note(jump_months))
    if unclassified:
        notes.append(
            f"{unclassified} events had no classification known at their close and are not "
            "common stock (dropped from this common-only universe)"
        )
    if values.counts:
        notes.append(
            f"delisting valuation (policy {policy}): "
            + ", ".join(f"{k} {v}" for k, v in sorted(values.counts.items()))
        )
    notes.append(
        "price features count a name's own bars, not sessions (a halted day makes r5 or vol63 "
        "span more sessions); rel_volume reads volume on the split basis known at each event"
    )
    notes.append(
        "prices are read as of the end of the window, not as of each event day: a bar revised "
        "after its session shows its revised value in every earlier feature"
    )
    return notes


def _manifest(
    q: Question,
    frame: pl.DataFrame,
    fp: str,
    spec: str,
    cut: date,
    edge: tuple[date, str],
    vintage: datetime | None,
    notes: list[str],
    horizons: list[int],
    settings: Settings,
) -> dict[str, object]:
    n = frame.height
    columns = [
        {
            "name": c,
            "dtype": str(frame.schema[c]),
            "non_null": n - frame[c].null_count(),
        }
        for c in frame.columns
    ]
    by_era: list[dict[str, object]] = []
    for era in frame["era"].unique().sort().to_list():
        sub = frame.filter(pl.col("era") == era)
        row: dict[str, object] = {
            "era": era,
            "events": sub.height,
            "dates": sub["event_date"].n_unique(),
        }
        for h in horizons:
            labelled = sub.filter(pl.col(f"ret_h{h}").is_not_null())
            row[f"labelled_h{h}"] = labelled.height
            row[f"n_independent_h{h}"] = int(labelled[f"indep_h{h}"].sum() or 0)
            row[f"clusters_h{h}"] = labelled[f"block_h{h}"].n_unique()
        by_era.append(row)
    return {
        "name": q.name,
        "fingerprint": fp,
        "spec_sha256": spec,
        "frame_version": FRAME_VERSION,
        "read_cut": cut.isoformat(),
        "read_limit": {"date": edge[0].isoformat(), "edge": edge[1]},
        "store_vintage": None if vintage is None else vintage.astimezone(UTC).isoformat(),
        "events": n,
        "horizons": horizons,
        "insider_sessions": settings.explore.frame_insider_sessions,
        "drop_fraction": settings.explore.frame_drop_fraction,
        "delisting_policy": settings.explore.delisting_failure_return,
        "spec": q.params(),
        "columns": columns,
        "by_era": by_era,
        "notes": notes,
    }


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "frame"


def _replace_atomically(target: Path, write: Callable[[Path], None]) -> None:
    """Write to a uniquely named temp file beside `target`, then rename over it, so two
    runs never share a temp file and a reader never sees half a file."""
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        write(tmp)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _intact(path: Path, fp: str) -> bool:
    """True when `path` is a readable parquet frame carrying fingerprint `fp`."""
    try:
        got = pl.scan_parquet(path).select("fingerprint").head(1).collect()
    except (OSError, pl.exceptions.PolarsError):
        return False
    return got.height == 1 and got["fingerprint"][0] == fp


def write_frame(fr: Frame, directory: Path) -> tuple[Path, bool]:
    """Write the frame and its manifest into `directory`; returns the parquet path and
    whether it was written (False: an intact file with this fingerprint was already there).

    Same spec on the same store gives the same file name, so a rerun is a no-op. The
    parquet and the manifest are each written to a unique temp name and renamed in place,
    so overlapping runs of one frame write identical bytes and cannot corrupt each other.
    """
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{_slug(fr.name)}-{fr.fingerprint[:12]}"
    target = directory / f"{stem}.parquet"
    meta = directory / f"{stem}.json"
    if _intact(target, fr.fingerprint) and meta.exists():
        return target, False

    def write_rows(tmp: Path) -> None:
        fr.frame.write_parquet(tmp)

    _replace_atomically(target, write_rows)

    def write_manifest(tmp: Path) -> None:
        tmp.write_text(json.dumps(fr.manifest, indent=2, default=str) + "\n")

    _replace_atomically(meta, write_manifest)
    return target, True


def format_report(fr: Frame, path: Path, written: bool) -> str:
    """The measurement audit: coverage per column, and per era the events, the dates and
    `n_independent` (the events left with no overlapping windows) at each horizon."""
    m = fr.manifest
    horizons: list[int] = m["horizons"]  # type: ignore[assignment]
    n = int(m["events"])  # type: ignore[call-overload]
    out = [
        f"frame {fr.name}: {n} events, fingerprint {fr.fingerprint[:16]}",
        f"{'wrote' if written else 'already on disk (same fingerprint)'}: {path}",
        "",
        f"{'column':<26}{'non-null':>10}{'share':>8}",
    ]
    for col in m["columns"]:  # type: ignore[attr-defined]
        nn = int(col["non_null"])
        out.append(f"{col['name']:<26}{nn:>10}{(nn / n if n else math.nan):>8.1%}")
    out += ["", "by era (n_independent: events left with no overlapping windows per name)"]
    head = f"{'era':<14}{'events':>8}{'dates':>7}"
    for h in horizons:
        head += f"{f'labelled h{h}':>14}{f'n_indep h{h}':>13}{f'clusters h{h}':>14}"
    out.append(head)
    for r in m["by_era"]:  # type: ignore[attr-defined]
        line = f"{r['era']:<14}{r['events']:>8}{r['dates']:>7}"
        for h in horizons:
            line += (
                f"{r[f'labelled_h{h}']:>14}{r[f'n_independent_h{h}']:>13}{r[f'clusters_h{h}']:>14}"
            )
        out.append(line)
    out += ["", *[f"note: {x}" for x in m["notes"]]]  # type: ignore[attr-defined]
    return "\n".join(out)
