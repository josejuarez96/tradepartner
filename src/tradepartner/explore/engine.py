"""Run a question over ONE read-only store connection; writes nothing.

Rules (stated once, they are the caveats the output prints):
* Reads happen as of the close of the last session before the earliest of the config
  fence (`explore.fence_date`) and any registered holdout start (`hypotheses.holdout_start`,
  oracle family aside), so nothing known at or after that boundary is read. With neither
  the run is refused (#3784).
* Entry is the next session's open after the event day; exit is the close `h` sessions
  after the event day (a name whose bars stop keeps its last close).
* An event whose exit would fall after the last readable session is dropped, not
  truncated, so no outcome mixes full and partial windows.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import duckdb
import polars as pl

from tradepartner.calendar import all_sessions, last_completed_session, session_close
from tradepartner.config import Settings
from tradepartner.explore import stats
from tradepartner.explore.conditions import CONDITIONS, Ctx
from tradepartner.explore.spec import Condition, Question, QuestionError
from tradepartner.store import registry
from tradepartner.store.asof import (
    adjusted_prices_as_of,
    packaged_dividend_reviews,
    prices_as_of,
    sec_form4_transactions_as_of,
    statement_facts_as_of,
)
from tradepartner.store.classify import classifications_as_of
from tradepartner.store.master import securities_as_of

BLOCK_MIN = 21  # sessions in a month
ORACLE_FAMILY = "oracle"  # test-only family; its holdout is not a real exam (store.registry)


@dataclass(frozen=True)
class Row:
    """The numbers for one horizon."""

    horizon: int
    events: int
    dates: int
    independent: int
    blocks: int
    mean_event: float
    median_event: float
    mean_comparison: float | None
    median_comparison: float | None
    comparison_n: int
    diff: float | None
    se: float | None
    t: float | None
    same_date_diff: float | None
    same_date_t: float | None
    same_date_dates: int
    clusters: int
    block: int = 21
    # same-date mean difference inside each configured era (None: no dates there)
    era_diffs: tuple[float | None, ...] = ()


@dataclass(frozen=True)
class Result:
    name: str
    outcome: str
    rows: list[Row]
    holdout_start: date | None
    last_session: date
    window: tuple[date | None, date]
    notes: list[str] = field(default_factory=list)


def read_limit(conn: duckdb.DuckDBPyConnection, fence: date | None = None) -> tuple[date, str]:
    """The first day that may NOT be read, and the edge that sets it.

    The earliest of: the config fence date, the holdout start of any registered non-oracle
    hypothesis, the day
    after the development boundary (ADR 0016: no in-sample read passes it) and the start
    of any research dataset's sealed period. With no config fence and no registered
    holdout the read is refused (`QuestionError`): an unfenced read could reach the
    holdout.
    """
    edges: list[tuple[date, str]] = []
    hypothesis_edge = False
    if fence is not None:
        edges.append((fence, "config fence"))
    try:
        row = conn.execute(
            "SELECT MIN(holdout_start) FROM hypotheses WHERE family <> ?", [ORACLE_FAMILY]
        ).fetchone()
        if row is not None and row[0] is not None:
            edges.append((row[0], "holdout start"))
            hypothesis_edge = True
    except duckdb.CatalogException:
        pass
    boundary = registry.boundary_date(conn)
    if boundary is not None:
        edges.append((boundary + timedelta(days=1), "development boundary"))
    if _has(conn, "research_datasets"):
        for (raw,) in conn.execute("SELECT sealed_periods_json FROM research_datasets").fetchall():
            for start, _end in json.loads(raw or "[]"):
                edges.append((date.fromisoformat(start), "sealed research period"))
    if fence is None and not hypothesis_edge:
        raise QuestionError(
            "no holdout fence: set `explore.fence_date` or register a hypothesis "
            "(`hypotheses.holdout_start`); an explore read without one is refused"
        )
    return min(edges)


def _has(conn: duckdb.DuckDBPyConnection, table: str) -> bool:
    found = conn.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name = ?", [table]
    ).fetchone()
    return found is not None


def _spy_id(conn: duckdb.DuckDBPyConnection, symbol: str) -> str | None:
    row = conn.execute(
        "SELECT security_id FROM listings WHERE ticker = ? AND NOT retracted "
        "AND security_id IN (SELECT security_id FROM securities WHERE benchmark) "
        "ORDER BY known_at DESC LIMIT 1",
        [symbol],
    ).fetchone()
    return None if row is None else str(row[0])


def _cut(limit: date | None, now: datetime) -> date:
    """The last session that may be read: before the read limit, and already closed."""
    last = last_completed_session(now)
    if limit is None:
        return last
    before = [d for d in all_sessions() if d < limit]
    if not before:
        raise QuestionError(f"no session precedes the read limit {limit}")
    return min(before[-1], last)


def _outcome(p: pl.DataFrame, max_si: int, h: int, kind: str, spy_id: str | None) -> pl.DataFrame:
    """`rid, y` for the rows whose whole window `si+1 .. si+h` is readable."""
    if kind == "vol_change":
        lr = (pl.col("close") / pl.col("close").shift(1)).log().over("security_id")
        d = p.with_columns(lr.alias("lr")).with_columns(
            pl.col("lr").rolling_std(h, min_samples=h).over("security_id").alias("pv")
        )
        d = d.with_columns(
            pl.col("pv").shift(-h).over("security_id").alias("fv"),
            pl.col("si").shift(-h).over("security_id").alias("sih"),
        )
        d = d.filter((pl.col("sih") == pl.col("si") + h) & (pl.col("sih") <= max_si))
        return d.select("rid", ((pl.col("fv") - pl.col("pv")) * math.sqrt(252)).alias("y"))
    bars = p.select("security_id", "si", "open", "close").sort("si")
    e = (
        p.select("rid", "security_id", "si")
        .with_columns((pl.col("si") + 1).alias("esi"), (pl.col("si") + h).alias("xsi"))
        .filter(pl.col("xsi") <= max_si)
        .join(
            bars.select("security_id", pl.col("si").alias("esi"), pl.col("open").alias("eopen")),
            on=["security_id", "esi"],
        )
        .sort("xsi")
        .join_asof(
            bars.select("security_id", pl.col("si").alias("bsi"), pl.col("close").alias("xclose")),
            left_on="xsi",
            right_on="bsi",
            by="security_id",
            strategy="backward",
            check_sortedness=False,
        )
        .with_columns((pl.col("xclose") / pl.col("eopen") - 1).alias("r"))
    )
    if kind == "excess_spy":
        if spy_id is None:
            raise QuestionError("excess over SPY needs the SPY benchmark in the store")
        spy = e.filter(pl.col("security_id") == spy_id).select("si", pl.col("r").alias("rspy"))
        e = e.join(spy, on="si").with_columns((pl.col("r") - pl.col("rspy")).alias("r"))
    return e.select("rid", pl.col("r").alias("y"))


def _flags(ctx: Ctx, conds: tuple[Condition, ...]) -> tuple[pl.Series, pl.Series]:
    """(all true, all known) for an AND of conditions, one value per panel row."""
    hit = pl.Series([True] * ctx.p.height)
    known = pl.Series([True] * ctx.p.height)
    for c in conds:
        s = CONDITIONS[c.name].build(ctx, c.params)
        hit = hit & s.fill_null(False)
        known = known & s.is_not_null()
    return hit, known


def _panel(
    conn: duckdb.DuckDBPyConnection, settings: Settings, q: Question, t: datetime, cut: date
) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    start = q.universe.start
    adj = adjusted_prices_as_of(
        conn,
        t,
        None,
        include_dividends=True,
        settings=settings,
        traded_only=True,
        sessions_from=start,
        dividend_reviews=packaged_dividend_reviews(),
    )
    raw = prices_as_of(conn, t, None, traded_only=True, sessions_from=start)
    if adj.is_empty():
        raise QuestionError("no prices readable before the cut")
    sessions = [d for d in all_sessions() if d <= cut and (start is None or d >= start)]
    first = adj["session"].min()
    sessions = [d for d in sessions if d >= first]  # type: ignore[operator]
    cal = pl.DataFrame({"session": sessions, "si": list(range(len(sessions)))}).with_columns(
        pl.col("si").cast(pl.Int32),
        pl.col("session")
        .map_elements(session_close, return_dtype=pl.Datetime("us", "UTC"))
        .alias("cl"),
    )
    p = (
        adj.select("security_id", "session", "open", "close")
        .join(
            raw.select("security_id", "session", pl.col("close").alias("rclose"), "volume"),
            on=["security_id", "session"],
        )
        .join(cal, on="session")
        .sort("security_id", "si")
        .with_row_index("rid")
        .with_columns(
            (pl.col("rclose") * pl.col("volume"))
            .rolling_median(20, min_samples=10)
            .over("security_id")
            .alias("dv20")
        )
    )
    return p, cal, raw


@dataclass(frozen=True)
class Loaded:
    """Everything a question reads from the store, taken as of one instant."""

    p: pl.DataFrame
    cal: pl.DataFrame
    spy_id: str | None
    ctx: Ctx
    bench: list[str]
    common_ids: list[str] | None


def load(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    q: Question,
    t: datetime,
    cut: date,
    release: Callable[[], None] | None = None,
) -> Loaded:
    """Read the panel and the extra tables `q` needs, as of `t`, sessions up to `cut`.

    `release`, when given, is called once every store read is done."""
    needs = q.needs()
    if "f4" in needs and not settings.events.sec_forms_read_enabled:
        raise QuestionError(
            "insider conditions need Form 4 rows, but `events.sec_forms_read_enabled` is "
            "off in the config; enable it (owner's setting) and rerun. No events were "
            "computed, which is not the same as zero events."
        )
    p, cal, _ = _panel(conn, settings, q, t, cut)
    spy_id = _spy_id(conn, settings.ingest.reference_symbol)
    secs = securities_as_of(conn, t)
    bench = secs.filter(pl.col("benchmark"))["security_id"].to_list()
    ciks = secs.select("security_id", "cik").drop_nulls()
    f4 = sec_form4_transactions_as_of(conn, t, settings=settings) if "f4" in needs else None
    facts = statement_facts_as_of(conn, t) if "facts" in needs else None
    common_ids: list[str] | None = None
    if q.universe.common_only:
        common = classifications_as_of(conn, t).filter(pl.col("security_type") == "common")
        common_ids = common["security_id"].to_list()
    if release is not None:
        release()
    return Loaded(p, cal, spy_id, Ctx(p, cal, spy_id, ciks, f4, facts), bench, common_ids)


def eligibility(q: Question, bench: list[str], common_ids: list[str] | None) -> pl.Expr:
    """The universe filter of `q` as one expression over the panel (shared with screens)."""
    u = q.universe
    elig = (pl.col("rclose") >= u.min_price) & (pl.col("dv20") >= u.min_median_dollar_volume)
    elig = elig & ~pl.col("security_id").is_in(bench)
    if common_ids is not None:
        elig = elig & pl.col("security_id").is_in(common_ids)
    return elig


def event_flags(ld: Loaded, q: Question) -> tuple[pl.Series, pl.Series]:
    """(event, known) for `q`'s event conditions, one value per panel row; `event` already
    requires every condition to be known."""
    ev, ev_known = _flags(ld.ctx, q.event)
    return ev & ev_known, ev_known


def run_question(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    q: Question,
    now: datetime,
    cost_bp: float | None = None,
    release: Callable[[], None] | None = None,
) -> Result:
    """Answer `q` from the store behind `conn` as of `now`, clipped at the holdout.

    `release`, when given, is called once every store read is done and before any
    computing, so a long run does not hold the store's file lock (paper run, ingest).
    """
    edge = read_limit(conn, settings.explore.fence_date)
    boundary = edge[0]
    cut = _cut(boundary, now)
    t = session_close(cut)
    ld = load(conn, settings, q, t, cut, release)
    p, cal, spy_id, ctx = ld.p, ld.cal, ld.spy_id, ld.ctx
    # the last session an outcome window may reach: the cut, and never beyond the last bar
    # actually read (an unfinished ingest must not make every name look delisted)
    max_si = min(int(cal["si"].max()), int(p["si"].max()))  # type: ignore[arg-type]

    ev, ev_known = event_flags(ld, q)
    if q.comparison_kind == "conditions":
        c_hit, c_known = _flags(ctx, q.comparison)
        cmp_ = c_hit & c_known & ~ev
    elif q.comparison_kind in ("all_other", "same_date_fail"):
        cmp_ = ev_known & ~ev
    else:
        cmp_ = pl.Series([False] * p.height)

    u = q.universe
    elig = eligibility(q, ld.bench, ld.common_ids)
    d = p.with_columns(ev.alias("ev"), cmp_.alias("cmp")).filter(
        elig & (pl.col("ev") | pl.col("cmp"))
    )
    if q.comparison_kind == "same_date_fail":
        days = d.filter(pl.col("ev"))["si"].unique()
        d = d.filter(pl.col("ev") | pl.col("si").is_in(days.to_list()))
    if u.end is not None:
        d = d.filter(pl.col("session") <= u.end)

    rows: list[Row] = []
    for h in q.horizons:
        y = _outcome(p, max_si, h, q.outcome, spy_id)
        if cost_bp and q.outcome != "vol_change":
            y = y.with_columns(pl.col("y") - cost_bp / 1e4)  # round trip, every row alike
        dh = d.join(y, on="rid").drop_nulls("y")
        if q.comparison_kind == "same_date_fail":
            # comparison dates are those of the events that kept an outcome at this horizon
            event_days = dh.filter(pl.col("ev"))["si"].unique().to_list()
            dh = dh.filter(pl.col("ev") | pl.col("si").is_in(event_days))
        # clusters are blocks of max(horizon, one month) sessions, so windows that overlap
        # in time fall in the same or adjacent blocks rather than in unrelated ones
        dh = dh.with_columns((pl.col("si") // max(h, BLOCK_MIN)).cast(pl.Utf8).alias("blk"))
        if q.outcome == "excess_comparison":
            m = dh.filter(pl.col("cmp")).group_by("si").agg(pl.col("y").mean().alias("m"))
            dh = dh.join(m, on="si").with_columns((pl.col("y") - pl.col("m")).alias("y"))
        rows.append(_row(dh, h, q.comparison_kind is not None, settings.explore.eras))
    notes = []
    notes.append(f"{edge[1]} {edge[0]} sets the limit; reads stop at the close of {cut}")
    notes.append(
        "Prices are read as of the end of the window, not as of each event day: a bar revised "
        "after its session (a correction, a later split or dividend) shows its revised value "
        "in every earlier flag. The store stamps bulk-loaded history with its load time, so a "
        "per-event-day read is not available here."
    )
    return Result(
        q.name,
        q.outcome,
        rows,
        boundary,
        cut,
        (p["session"].min(), cut),  # type: ignore[arg-type]
        notes,
    )


def _row(
    dh: pl.DataFrame, h: int, has_comparison: bool, eras: list[tuple[date, date]] | None = None
) -> Row:
    e = dh.filter(pl.col("ev"))
    c = dh.filter(pl.col("cmp"))
    nan = float("nan")
    blocks = stats.date_blocks(e["si"].to_list(), h)
    indep = stats.independent_events(e["si"].to_list(), e["security_id"].to_list(), h)
    diff = se = t = sd = sd_t = None
    clusters = 0
    sd_dates = 0
    era_diffs: tuple[float | None, ...] = ()
    if has_comparison and e.height and c.height:
        both = dh.select("y", "blk", pl.col("ev"))
        diff, se, clusters = stats.cluster_diff(
            both["y"].to_list(), both["ev"].to_list(), both["blk"].to_list()
        )
        t = diff / se if se and not math.isnan(se) else nan
        per = (
            dh.group_by("si", "blk", "ev")
            .agg(pl.col("y").mean(), pl.col("session").first())
            .pivot(on="ev", index=["si", "blk", "session"], values="y", aggregate_function="first")
            .drop_nulls()
        )
        sd_dates = per.height
        if sd_dates:
            dd = (per["true"] - per["false"]).to_list()
            sd, sd_se, _ = stats.cluster_mean(dd, per["blk"].to_list())
            sd_t = sd / sd_se if sd_se and not math.isnan(sd_se) else nan
            era_diffs = _era_diffs(per, eras or [])
    elif not has_comparison and e.height:
        diff, se, clusters = stats.cluster_mean(e["y"].to_list(), e["blk"].to_list())
        t = diff / se if se and not math.isnan(se) else nan
    return Row(
        h,
        e.height,
        e["si"].n_unique() if e.height else 0,
        indep,
        blocks,
        float(e["y"].mean()) if e.height else nan,  # type: ignore[arg-type]
        float(e["y"].median()) if e.height else nan,  # type: ignore[arg-type]
        float(c["y"].mean()) if c.height else None,  # type: ignore[arg-type]
        float(c["y"].median()) if c.height else None,  # type: ignore[arg-type]
        c.height,
        diff,
        se,
        t,
        sd,
        sd_t,
        sd_dates,
        clusters,
        max(h, BLOCK_MIN),
        era_diffs,
    )


def _era_diffs(per: pl.DataFrame, eras: list[tuple[date, date]]) -> tuple[float | None, ...]:
    """Mean same-date difference over the dates inside each era (None with no dates)."""
    out: list[float | None] = []
    for lo, hi in eras:
        sub = per.filter((pl.col("session") >= lo) & (pl.col("session") <= hi))
        out.append(None if sub.is_empty() else float((sub["true"] - sub["false"]).mean()))  # type: ignore[arg-type]
    return tuple(out)
