"""Run a question over ONE read-only store connection; writes nothing.

Rules (stated once, they are the caveats the output prints):
* Reads happen as of the close of the last session before the earliest of the config
  fence (`explore.fence_date`) and any registered holdout start (`hypotheses.holdout_start`,
  oracle family aside), so nothing known at or after that boundary is read. With neither
  the run is refused (#3784).
* Entry is the next session's open after the event day; exit is the close `h` sessions
  after the event day.
* `common_only` classifies each name as of its event's close (the revision known by then,
  never a later one); a name with none known is not common and is counted.
* A name whose bars stop inside the window and whose listing is delisted exits at its
  last close times the delisting value (`backtest.delisting_value`, version
  `explore.delisting_failure_return`). That is outcome measurement, so it uses everything
  known by the read limit (the Form 25, reason revisions, merger terms), as a holder
  bears the loss whenever it becomes public; event selection and features stay as of the
  event. A name whose bars stop with no delisting record by the limit keeps its last
  close. Both are counted.
* An event whose exit would fall after the last readable session is dropped, not
  truncated, so no outcome mixes full and partial windows.
"""

from __future__ import annotations

import json
import logging
import math
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

import duckdb
import numpy as np
import polars as pl

from tradepartner.backtest.delisting_value import (
    delisting_exit_factor,
    delisting_exit_valuation,
    ended_listings,
    merger_exit_frame,
)
from tradepartner.calendar import all_sessions, last_completed_session, session_close
from tradepartner.config import Settings
from tradepartner.config_backtest import DELISTING_POLICIES, DelistingFailureReturn
from tradepartner.explore import stats
from tradepartner.explore.conditions import CONDITIONS, Ctx
from tradepartner.explore.spec import Condition, Question, QuestionError
from tradepartner.store import registry
from tradepartner.store.asof import (
    _adjustment_events_as_of,
    _has_table,
    adjusted_prices_as_of,
    packaged_dividend_reviews,
    prices_as_of,
    refuse_forked_chains,
    sec_form4_transactions_as_of,
    statement_facts_as_of,
)
from tradepartner.store.classify import classification_revisions_as_of, classifications_as_of
from tradepartner.store.delistings import listing_ends_as_of
from tradepartner.store.jump_guard import listed_months, mark_panel, present_months
from tradepartner.store.master import securities_as_of

_log = logging.getLogger(__name__)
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
    # events of this horizon that exit after a delisted name's last bar (valued by the policy)
    delisted: int = 0
    # events dropped from a common-only universe for want of a classification known by then
    unclassified: int = 0
    # events that exit after the last bar of a name with no delisting record (last close kept)
    stopped_no_record: int = 0
    # comparison rows of this horizon valued as delisted exits (same policy as the events)
    comparison_delisted: int = 0
    # clustered SE of the same-date difference (`same_date_t` = `same_date_diff` / this)
    same_date_se: float | None = None
    # clusters G behind `same_date_se`: intervals and promotion read t(G - 1) (#3891)
    same_date_clusters: int = 0
    # #3831: the same look's headline under the OTHER delisting policy (None only when the
    # configured policy is `none`, or when the other policy could not value an exit); the
    # event count is unchanged, only the valued exits differ
    other_policy: str | None = None
    mean_event_other: float | None = None
    median_event_other: float | None = None
    mean_comparison_other: float | None = None
    median_comparison_other: float | None = None
    # the difference and its t computed under the other policy (None without a comparison)
    diff_other: float | None = None
    t_other: float | None = None
    same_date_diff_other: float | None = None
    same_date_t_other: float | None = None


@dataclass(frozen=True)
class Result:
    name: str
    outcome: str
    rows: list[Row]
    holdout_start: date | None
    last_session: date
    window: tuple[date | None, date]
    notes: list[str] = field(default_factory=list)
    # #3831: the other delisting policy this look also reports, and its own notes (its
    # counts and refusals); a look is one plan and one result, this is part of it
    other_policy: str | None = None
    other_policy_notes: list[str] = field(default_factory=list)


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


def _outcome(
    p: pl.DataFrame,
    max_si: int,
    h: int,
    kind: str,
    spy_id: str | None,
    stops: pl.DataFrame,
    factors: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """`rid, y, dl, nr, xsi` for the rows whose whole window `si+1 .. si+h` is readable.

    `stops` (`security_id, last_si, ended`) holds the names whose bars stop before
    the last readable session. A row that exits after its name's last bar is `dl` when
    the listing is delisted by the read limit (its exit is the
    last close times the delisting value from `factors`, `security_id, factor`, one
    per name; 1.0 when none is given) and `nr` otherwise (the last close).
    `xsi` is the exit session index (null for `vol_change`)."""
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
        return d.select(
            "rid",
            ((pl.col("fv") - pl.col("pv")) * math.sqrt(252)).alias("y"),
            pl.lit(False).alias("dl"),
            pl.lit(False).alias("nr"),
            pl.lit(None, dtype=pl.Int32).alias("xsi"),
        )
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
        .join(stops, on="security_id", how="left")
        .with_columns(
            (pl.col("xsi") > pl.col("last_si")).fill_null(False).alias("past"),
        )
        .with_columns(
            # outcome measurement: delisted by the read limit, whenever the filing came;
            # evidence after the limit leaves the last close (counted)
            (pl.col("past") & pl.col("ended").fill_null(False)).alias("dl"),
        )
        .with_columns(
            (pl.col("past") & ~pl.col("dl")).alias("nr"),
        )
    )
    if factors is not None:
        e = e.join(factors, on="security_id", how="left")
    else:
        e = e.with_columns(pl.lit(None, dtype=pl.Float64).alias("factor"))
    e = e.with_columns(
        (
            pl.col("xclose")
            * pl.when(pl.col("dl")).then(pl.col("factor").fill_null(1.0)).otherwise(1.0)
            / pl.col("eopen")
            - 1
        ).alias("r")
    )
    if kind == "excess_spy":
        if spy_id is None:
            raise QuestionError("excess over SPY needs the SPY benchmark in the store")
        spy = e.filter(pl.col("security_id") == spy_id).select("si", pl.col("r").alias("rspy"))
        e = e.join(spy, on="si").with_columns((pl.col("r") - pl.col("rspy")).alias("r"))
    return e.select("rid", pl.col("r").alias("y"), "dl", "nr", "xsi")


@dataclass(frozen=True)
class _StopReads:
    """What valuing delisting exits needs, read from the store at the cut (before it is
    released): the names whose bars stop early and, for those with an ended listing, the
    listing, every reason revision and every merger revision known by the cut (each exit
    later picks the revisions known by its own close)."""

    stopped: pl.DataFrame  # security_id, last_si, last_session, last_rclose
    ended: dict[str, dict[str, object]]
    reasons: dict[str, list[dict[str, object]]]
    mergers: dict[str, list[dict[str, object]]]
    # (security_id, source_action_id, effective_date) -> the acquirer's raw close that day
    acquirer_close: dict[tuple[str, str, date], float | None]


def _read_stops(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    t: datetime,
    cut: date,
    p: pl.DataFrame,
    max_si: int,
) -> _StopReads:
    """The names whose last bar is before `max_si`, with delisting facts known at `t`."""
    stopped = (
        p.sort("security_id", "si")
        .group_by("security_id")
        .agg(
            pl.col("si").last().alias("last_si"),
            pl.col("session").last().alias("last_session"),
            pl.col("rclose").last().alias("last_rclose"),
        )
        .filter(pl.col("last_si") < max_si)
    )
    ids = stopped["security_id"].to_list()
    if not ids:
        return _StopReads(stopped, {}, {}, {}, {})
    ends = listing_ends_as_of(conn, t, settings, ids)
    ended = ended_listings(ends, cut)
    wanted = sorted(ended)
    reasons: dict[str, list[dict[str, object]]] = defaultdict(list)
    mergers: dict[str, list[dict[str, object]]] = defaultdict(list)
    closes: dict[tuple[str, str, date], float | None] = {}
    if wanted and settings.explore.delisting_failure_return != "none":
        marks = ", ".join("?" for _ in wanted)
        # every revision known by `t`; the latest of each is used for every exit of the name
        for row in (
            conn.execute(
                f"SELECT * FROM delisting_reasons WHERE known_at <= ? AND security_id IN ({marks})",
                [t, *wanted],
            )
            .pl()
            .iter_rows(named=True)
        ):
            reasons[str(row["security_id"])].append(row)
        for row in (
            conn.execute(
                f"SELECT * FROM mergers WHERE known_at <= ? AND security_id IN ({marks})",
                [t, *wanted],
            )
            .pl()
            .iter_rows(named=True)
        ):
            mergers[str(row["security_id"])].append(row)
        frame = merger_exit_frame(
            conn, t, wanted, lambda at, sids: refuse_forked_chains(conn, at, sids)
        )
        for row in frame.iter_rows(named=True):
            key = (str(row["security_id"]), str(row["source_action_id"]), row["effective_date"])
            closes[key] = row["acquirer_raw_close"]
    return _StopReads(stopped, ended, dict(reasons), dict(mergers), closes)


def _stops_frame(reads: _StopReads) -> pl.DataFrame:
    """`_outcome`'s `stops` frame: each stopped name's last bar and whether its listing is
    delisted by the read limit."""
    rows = [
        {
            "security_id": str(r["security_id"]),
            "last_si": r["last_si"],
            "ended": str(r["security_id"]) in reads.ended,
        }
        for r in reads.stopped.iter_rows(named=True)
    ]
    schema = {
        "security_id": pl.Utf8,
        "last_si": pl.Int32,
        "ended": pl.Boolean,
    }
    return pl.DataFrame(rows, schema=schema)


def _latest_by(rows: list[dict[str, object]], key: tuple[str, ...]) -> list[dict[str, object]]:
    """The latest revision per `key` (every row was read as known by the read limit)."""
    best: dict[tuple[object, ...], dict[str, object]] = {}
    for row in rows:
        known = row["known_at"]
        assert isinstance(known, datetime)
        k = tuple(row[c] for c in key)
        held = best.get(k)
        if held is None or known > held["known_at"]:  # type: ignore[operator]
            best[k] = row
    return list(best.values())


class _ExitValues:
    """The delisting value of a name's exit after its last bar, memoised, from everything
    known by the read limit (the Form 25, the reason revisions, the merger terms). This
    measures what a holder realised, not what a decision could know at the exit, so it
    reads the whole record up to the limit; event selection and features stay as-of the
    event. A name whose evidence arrives only after the limit is not delisted here and
    keeps its last close. Counts every valuation."""

    def __init__(
        self,
        reads: _StopReads,
        settings: Settings,
        policy: DelistingFailureReturn | None = None,
        *,
        last_close_unshocked: bool = False,
        notes: list[str] | None = None,
    ) -> None:
        # #3856: the other-policy caveat keeps the last close where its policy refuses
        self.last_close_unshocked = last_close_unshocked
        self.notes = notes if notes is not None else []
        self.reads = reads
        self.policy: DelistingFailureReturn = (
            policy if policy is not None else settings.explore.delisting_failure_return
        )
        self.terms = DELISTING_POLICIES[self.policy]
        self.counts: dict[str, int] = defaultdict(int)
        self._memo: dict[str, float] = {}
        self._rclose = dict(
            zip(
                reads.stopped["security_id"].to_list(),
                reads.stopped["last_rclose"].to_list(),
                strict=True,
            )
        )

    def factor(self, sid: str) -> float:
        """The factor on `sid`'s last close for an exit after its last bar."""
        if sid not in self._memo:
            self._memo[sid] = self._factor(sid)  # one valuation per name: the counts add up
        return self._memo[sid]

    def _factor(self, sid: str) -> float:
        listing = self.reads.ended[sid]
        reasons = _latest_by(
            self.reads.reasons.get(sid, []),
            (
                "delisting_form",
                "delisting_class_title",
                "delisting_exchange",
                "delisting_filed_at",
            ),
        )
        mergers: list[dict[str, object]] = []
        for m in _latest_by(self.reads.mergers.get(sid, []), ("source_action_id",)):
            eff = m["effective_date"]
            assert isinstance(eff, date)
            close = self.reads.acquirer_close.get((sid, str(m["source_action_id"]), eff))
            mergers.append({**m, "acquirer_raw_close": close})
        final = listing.get("end_session")
        try:
            valuation = delisting_exit_valuation(
                sid,
                listing,
                reasons,
                mergers,
                final if isinstance(final, date) else None,
                self.terms,
                self.policy,
                self.counts,
            )
        except ValueError as err:
            if self.last_close_unshocked:
                self._memo[sid] = 1.0
                if not any(sid in note for note in self.notes):
                    self.notes.append(f"{sid} keeps its last close under {self.policy}: {err}")
                return 1.0
            raise QuestionError(str(err)) from err
        out = delisting_exit_factor(valuation, float(self._rclose[sid]))
        self._memo[sid] = out
        return out


def valued_outcome(
    d: pl.DataFrame,
    p: pl.DataFrame,
    max_si: int,
    h: int,
    kind: str,
    spy_id: str | None,
    stops: pl.DataFrame,
    values: _ExitValues,
    settings: Settings,
) -> pl.DataFrame:
    """`_outcome` with delisted exits valued: the rows of `d` whose retained window crosses
    their delisted name's last bar take the delisting value (`values`, everything known by
    the read limit); only the names those rows need are valued, so nothing else can refuse."""
    y = _outcome(p, max_si, h, kind, spy_id, stops)
    if settings.explore.delisting_failure_return != "none" and kind != "vol_change":
        used = (
            d.select("rid")
            .join(y.drop_nulls("y").filter(pl.col("dl")), on="rid")
            .join(p.select("rid", "security_id"), on="rid")
            .select("security_id")
            .unique()
        )
        if used.height:
            factors = []
            for sid in sorted(used["security_id"].to_list()):
                # `factor` is called here, not inside the DataFrame build, so a value its
                # policy cannot read is a per-name refusal (`last_close_unshocked` sees it)
                factors.append({"security_id": sid, "factor": values.factor(sid)})
            fac = pl.DataFrame(factors, schema={"security_id": pl.Utf8, "factor": pl.Float64})
            y = _outcome(p, max_si, h, kind, spy_id, stops, fac)
    return y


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


class _EventPrices:
    """Evaluate event-vintage prices one security at a time."""

    def __init__(self, p: pl.DataFrame, raw: pl.DataFrame, actions: pl.DataFrame) -> None:
        volume = (
            pl.col("volume").cast(pl.Float64)
            if "volume" in raw.columns
            else pl.lit(None, dtype=pl.Float64).alias("volume")
        )
        base = (
            p.select("rid", "security_id", "session", "cl")
            .join(
                raw.select("security_id", "session", "close", volume),
                on=["security_id", "session"],
            )
            .sort("rid")
        )
        self.length = base.height
        self.spans: dict[str, tuple[int, list[date], list[datetime], np.ndarray[Any, Any]]] = {}
        self.volumes: dict[str, np.ndarray[Any, Any]] = {}
        for key, part in base.partition_by(
            "security_id", as_dict=True, maintain_order=True
        ).items():
            frame = part.sort("rid")
            self.spans[key[0]] = (
                int(frame["rid"][0]),
                frame["session"].to_list(),
                frame["cl"].to_list(),
                frame["close"].to_numpy(),
            )
            self.volumes[key[0]] = frame["volume"].to_numpy().astype(float)
        revisions: dict[tuple[str, str, str | date], list[dict[str, Any]]] = defaultdict(list)
        for action in actions.iter_rows(named=True):
            key = (
                (action["security_id"], action["source_action_id"], "")
                if action["source_action_id"]
                else (action["security_id"], action["action_type"], action["ex_date"])
            )
            revisions[key].append(action)
        self.active: dict[str, list[tuple[dict[str, Any], datetime | None]]] = defaultdict(list)
        for history in revisions.values():
            own = sorted((a for a in history if a.get("_own", 0) == 0), key=lambda a: a["known_at"])
            inherited = sorted(
                (a for a in history if a.get("_own", 0) != 0), key=lambda a: a["known_at"]
            )
            for rows in (inherited, own):
                for i, action in enumerate(rows):
                    if action["cancelled"] or action["factor"] is None:
                        continue
                    next_known = rows[i + 1]["known_at"] if i + 1 < len(rows) else None
                    if rows is inherited and own:
                        next_known = (
                            min(next_known, own[0]["known_at"])
                            if next_known
                            else own[0]["known_at"]
                        )
                    self.active[action["security_id"]].append((action, next_known))

    def for_security(self, sid: str, n: int, *, volume: bool = False) -> np.ndarray[Any, Any]:
        """Rows are lags 0..n; columns are event days of one security.

        Each cell is the bar `lag` bars before the event, on the basis of the actions
        known at the event's close with an ex-date after that bar and on or before the
        event. Closes take every such factor; `volume=True` reads volume instead, which
        only a split rescales (by the inverse of its price factor, #3869)."""
        _start, days, closes, raw = self.spans[sid]
        if volume:
            raw = self.volumes[sid]
        size = len(raw)
        window = np.full((n + 1, size), np.nan)
        for lag in range(n + 1):
            if lag < size:
                window[lag, lag:] = raw[: size - lag]
            delta = np.zeros(size + 1)
            for action, next_known in self.active.get(sid, []):
                if volume and action["action_type"] != "split":
                    continue
                first = bisect_left(days, action["ex_date"])
                lower = max(first, bisect_left(closes, action["known_at"]))
                upper = min(first + lag, size)
                if next_known is not None:
                    upper = min(upper, bisect_left(closes, next_known))
                if lower < upper:
                    factor = float(action["factor"])
                    if not math.isfinite(factor) or factor <= 0:
                        raise ValueError("invalid historical corporate-action factor")
                    log_factor = -math.log(factor) if volume else math.log(factor)
                    delta[lower] += log_factor
                    delta[upper] -= log_factor
            window[lag] *= np.exp(np.cumsum(delta[:-1]))
        return window

    def evaluate(self, name: str, n: int, side: str, threshold: float = 0.0) -> pl.Series:
        """Return a nullable flag per panel row with bounded working memory."""
        result: list[bool | None] = [None] * self.length
        for sid, (start, days, _closes, _raw) in self.spans.items():
            if n > len(days) or (name == "return" and n >= len(days)):
                continue
            w = self.for_security(sid, n)
            if name == "return":
                score = w[0] / w[n] - 1
                hit = score < threshold if side == "below" else score > threshold
                valid = np.isfinite(score)
            else:
                sample = w[:n]
                valid = np.isfinite(sample).all(axis=0)
                if name == "price_vs_sma":
                    ref = np.mean(sample, axis=0)
                    hit = w[0] < ref if side == "below" else w[0] > ref
                else:
                    ref = np.max(sample, axis=0) if side == "high" else np.min(sample, axis=0)
                    hit = w[0] >= ref if side == "high" else w[0] <= ref
            result[start : start + len(days)] = [
                bool(flag) if good else None for flag, good in zip(hit, valid, strict=True)
            ]
        return pl.Series(result)

    def rel_volume(self, n: int) -> pl.Series:
        """Each panel row's volume over the mean of its `n` prior bars, all on the split
        basis known at that row's close (#3869); null without `n` prior bars or volume,
        or with a zero base."""
        result: list[float | None] = [None] * self.length
        for sid, (start, days, _closes, _raw) in self.spans.items():
            if n >= len(days):
                continue
            w = self.for_security(sid, n, volume=True)
            base = np.mean(w[1:], axis=0)
            valid = np.isfinite(w).all(axis=0) & (base > 0)
            ratio = np.divide(w[0], base, out=np.full(len(days), np.nan), where=valid)
            result[start : start + len(days)] = [
                float(r) if good else None for r, good in zip(ratio, valid, strict=True)
            ]
        return pl.Series(result, dtype=pl.Float64)


def _price_windows(p: pl.DataFrame, raw: pl.DataFrame, actions: pl.DataFrame) -> _EventPrices:
    """Build an in-memory event-vintage price evaluator."""
    return _EventPrices(p, raw, actions)


def _late_bar_keys(
    conn: duckdb.DuckDBPyConnection, t: datetime, sessions: list[date], grace: int
) -> set[tuple[str, date]]:
    """Latest revised bars learned after the configured session grace.

    Requiring a prior revision excludes an initial bulk load, even when its
    import stamped every historical row at the load time.

    Keys are mapped through the chain known at `t`, as `prices_as_of` keys
    them: a correction stored under a predecessor is the successor's bar
    (#3872). A session both ids put rows on therefore counts once; whether
    that pair is a correction is the count-only question left to #3886.
    """
    if not sessions:
        return set()
    # no successor_chains table (a store below schema 31) is no chain, as the reads say
    chained = _has_table(conn, "successor_chains")
    chain = (
        "SELECT COALESCE(c.successor_id, p.security_id), p.session, "
        "arg_max(p.ingested_at, p.known_at), count(*) AS revisions "
        "FROM prices_daily p LEFT JOIN successor_chains c "
        "ON c.predecessor_id = p.security_id AND NOT c.retracted "
        "AND c.known_at <= ? AND NOT EXISTS ("
        "SELECT 1 FROM successor_chains n WHERE n.successor_id = c.successor_id "
        "AND n.ingested_at > c.ingested_at) "
        "WHERE p.known_at <= ? AND p.session <= ? "
        "GROUP BY 1, 2"
        if chained
        else "SELECT security_id, session, arg_max(ingested_at, known_at), count(*) "
        "FROM prices_daily WHERE known_at <= ? AND session <= ? GROUP BY security_id, session"
    )
    rows = conn.execute(
        f"SELECT * FROM ({chain}) WHERE revisions > 1",
        [t, t, sessions[-1]] if chained else [t, sessions[-1]],
    ).fetchall()
    index = {day: i for i, day in enumerate(sessions)}
    return {
        (sid, day)
        for sid, day, stored, _count in rows
        if day in index
        and index[day] + grace < len(sessions)
        and stored > session_close(sessions[index[day] + grace])
    }


@dataclass(frozen=True)
class Loaded:
    """Everything a question reads from the store, taken as of one instant."""

    p: pl.DataFrame
    cal: pl.DataFrame
    spy_id: str | None
    ctx: Ctx
    bench: list[str]
    common_ids: list[str] | None
    # set by `load(..., outcomes=True)`: classification revisions (each event is classified
    # as of its own close) and the delisting reads that value outcomes after a last bar
    revisions: pl.DataFrame | None = None
    stop_reads: _StopReads | None = None
    late_bars: set[tuple[str, date]] = field(default_factory=set)
    # #4169: flagged name-months the jump guard dropped from this read (`p` carries `jbad`, `jms`)
    jump_months: int = 0


def load(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    q: Question,
    t: datetime,
    cut: date,
    release: Callable[[], None] | None = None,
    outcomes: bool = False,
    extra_needs: frozenset[str] = frozenset(),
    revise_classes: bool = False,
    jump_guard: bool = False,
) -> Loaded:
    """Read the panel and the extra tables `q` needs, as of `t`, sessions up to `cut`.

    `release`, when given, is called once every store read is done. With `outcomes` (an
    event study) a common-only universe is read as classification revisions, to classify
    each event as of its own close, and the delisting reads that value exits after a last
    bar are taken; without it (a screen on one date) `common_ids` are the types known
    at `t`. `extra_needs` adds tables (`f4`, `facts`) beyond the conditions' own, and
    `revise_classes` reads the classification revisions even for a universe that is not
    common-only (an event frame carries each event's industry as of its close). A
    `rel_volume` condition, or `rel_volume` in `extra_needs`, builds the event-vintage
    windows too, so volume is read on each event's split basis (#3869). `jump_guard` (explore
    runs and frames only, never a screen or paper read) drops the audited exclusion list's
    name-months (#4169)."""
    needs = q.needs() | set(extra_needs)
    if "f4" in needs and not settings.events.sec_forms_read_enabled:
        raise QuestionError(
            "insider conditions need Form 4 rows, but `events.sec_forms_read_enabled` is "
            "off in the config; enable it (owner's setting) and rerun. No events were "
            "computed, which is not the same as zero events."
        )
    p, cal, raw = _panel(conn, settings, q, t, cut)
    guard = settings.jump_guard
    jump_months = (
        present_months(p, listed_months(guard, through=cut))
        if jump_guard
        else listed_months(guard).clear()
    )
    p = mark_panel(p, jump_months, guard)
    _log.info("jump guard: %d name-months dropped (read as of %s)", jump_months.height, t.date())
    price_conditions = [
        c
        for c in (*q.event, *q.comparison)
        if c.name
        in {
            "price_vs_sma",
            "return",
            "new_extreme",
            "spy_vs_sma",
            "spy_return",
            "first_crossing_return",
            "had_event",
        }
    ]
    width = max(
        (int(c.params.get("crossing_n", c.params["n"])) for c in price_conditions), default=0
    )
    volume_needed = "rel_volume" in extra_needs or any(
        c.name == "rel_volume" for c in (*q.event, *q.comparison)
    )
    windows = (
        _price_windows(
            p,
            raw,
            _adjustment_events_as_of(
                conn, t, settings, dividend_reviews=packaged_dividend_reviews()
            ),
        )
        if width or volume_needed
        else None
    )
    late_bars = (
        _late_bar_keys(
            conn,
            t,
            [d for d in all_sessions() if d <= cut],
            settings.explore.late_bar_grace_sessions,
        )
        if outcomes
        else set()
    )
    spy_id = _spy_id(conn, settings.ingest.reference_symbol)
    secs = securities_as_of(conn, t)
    bench = secs.filter(pl.col("benchmark"))["security_id"].to_list()
    ciks = secs.select("security_id", "cik").drop_nulls()
    f4 = sec_form4_transactions_as_of(conn, t, settings=settings) if "f4" in needs else None
    facts = statement_facts_as_of(conn, t) if "facts" in needs else None
    common_ids: list[str] | None = None
    revisions: pl.DataFrame | None = None
    stop_reads: _StopReads | None = None
    if outcomes:
        if q.universe.common_only or revise_classes:
            revisions = classification_revisions_as_of(conn, t)
        max_si = min(int(cal["si"].max()), int(p["si"].max()))  # type: ignore[arg-type]
        stop_reads = _read_stops(conn, settings, t, cut, p, max_si)
    elif q.universe.common_only:
        common = classifications_as_of(conn, t).filter(pl.col("security_type") == "common")
        common_ids = common["security_id"].to_list()
    if release is not None:
        release()
    ctx = Ctx(p, cal, spy_id, ciks, f4, facts, windows)
    return Loaded(
        p,
        cal,
        spy_id,
        ctx,
        bench,
        common_ids,
        revisions,
        stop_reads,
        late_bars,
        jump_months.height,
    )


def eligibility(q: Question, bench: list[str], common_ids: list[str] | None) -> pl.Expr:
    """The universe filter of `q` as one expression over the panel (shared with screens)."""
    u = q.universe
    elig = (pl.col("rclose") >= u.min_price) & (pl.col("dv20") >= u.min_median_dollar_volume)
    elig = elig & ~pl.col("jbad")  # #4169: a fake jump in its month or a trailing window
    elig = elig & ~pl.col("security_id").is_in(bench)
    if common_ids is not None:
        elig = elig & pl.col("security_id").is_in(common_ids)
    if u.top_n_by_liquidity is not None:
        rank = (
            pl.when(elig)
            .then(
                pl.struct(
                    (-pl.col("dv20")).alias("liquidity_desc"),
                    pl.col("security_id"),
                )
            )
            .otherwise(None)
            .rank("ordinal")
            .over("session")
        )
        elig = elig & (rank <= u.top_n_by_liquidity)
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
    ld = load(conn, settings, q, t, cut, release, outcomes=True, jump_guard=True)
    p, cal, spy_id, ctx = ld.p, ld.cal, ld.spy_id, ld.ctx
    # the last session an outcome window may reach: the cut, and never beyond the last bar
    # actually read (an unfinished ingest must not make every name look delisted)
    max_si = min(int(cal["si"].max()), int(p["si"].max()))  # type: ignore[arg-type]
    revisions, stop_reads = ld.revisions, ld.stop_reads
    assert stop_reads is not None

    ev, ev_known = event_flags(ld, q)
    if q.comparison_kind == "conditions":
        c_hit, c_known = _flags(ctx, q.comparison)
        cmp_ = c_hit & c_known & ~ev
    elif q.comparison_kind in ("all_other", "same_date_fail"):
        cmp_ = ev_known & ~ev
    else:
        cmp_ = pl.Series([False] * p.height)

    u = q.universe
    ranked_ids: pl.DataFrame | None = None
    unknown_ranked: pl.DataFrame | None = None
    if u.common_only and u.top_n_by_liquidity is not None:
        assert revisions is not None
        # A historical rank must form its denominator from the stock types known
        # at each session's close, before selecting the day's top liquid names.
        typed = classes_as_of_event(p.with_columns(ev.alias("ev")), revisions)
        unranked_q = replace(q, universe=replace(u, top_n_by_liquidity=None))
        elig = eligibility(unranked_q, ld.bench, None)
        unknown_ranked = typed.filter(elig & pl.col("ev") & pl.col("stype").is_null()).select("rid")
        ranked_ids = (
            typed.filter(pl.col("stype") == "common")
            .filter(eligibility(q, ld.bench, None))
            .select("rid")
        )
    else:
        elig = eligibility(q, ld.bench, ld.common_ids)
    d = p.with_columns(ev.alias("ev"), cmp_.alias("cmp")).filter(
        elig & (pl.col("ev") | pl.col("cmp"))
    )
    if ranked_ids is not None:
        d = d.join(ranked_ids, on="rid", how="semi")
    if u.end is not None:
        d = d.filter(pl.col("session") <= u.end)
    unclassified = d.clear().select("rid")
    if revisions is not None:
        # each row's type is the revision known by ITS event close, never a later one
        d, unclassified = _classified_as_of_event(d, revisions)
    if unknown_ranked is not None:
        unclassified = unknown_ranked
        if u.end is not None:
            unclassified = (
                p.select("rid", "session")
                .join(unclassified, on="rid", how="semi")
                .filter(pl.col("session") <= u.end)
                .select("rid")
            )
    if q.comparison_kind == "same_date_fail":
        days = d.filter(pl.col("ev"))["si"].unique()
        d = d.filter(pl.col("ev") | pl.col("si").is_in(days.to_list()))

    width = max(
        [
            19,  # median dollar volume always reads 20 bars
            *(
                int(c.params["n"])
                + (c.name in {"first_crossing_return", "had_event"})
                - (c.name in {"price_vs_sma", "new_extreme"})
                for c in q.event
                if "n" in c.params and c.name not in {"spy_vs_sma", "spy_return"}
            ),
        ]
    )
    late = pl.Series(
        "late",
        [(sid, day) in ld.late_bars for sid, day in p.select("security_id", "session").iter_rows()],
    )
    dependencies = p.with_columns(late).select(
        "rid",
        "security_id",
        "si",
        pl.col("late")
        .cast(pl.Int8)
        .rolling_max(width + 1, min_samples=1)
        .over("security_id")
        .alias("late"),
    )
    if any(c.name in {"first_crossing_return", "had_event"} for c in q.event):
        # Greedy spacing has unbounded history: changing an old crossing can change
        # which later crossings survive, even beyond one spacing interval.
        dependencies = dependencies.with_columns(
            pl.col("late").cum_max().over("security_id").alias("late")
        )
    spy_width = max(
        (
            int(c.params["crossing_n"]) + int(c.params["n"]) + 1
            if c.name == "had_event"
            else int(c.params["n"]) + (c.name == "spy_return")
            for c in q.event
            if c.name in {"spy_vs_sma", "spy_return", "had_event"}
        ),
        default=0,
    )
    spy_days: list[int] = []
    if spy_width and spy_id is not None:
        spy_days = (
            p.with_columns(late)
            .filter(pl.col("security_id") == spy_id)
            .select(
                "si",
                pl.col("late").cast(pl.Int8).rolling_max(spy_width, min_samples=1).alias("late"),
            )
            .filter(pl.col("late") == 1)["si"]
            .to_list()
        )
    rank_late_days: list[int] = []
    if u.top_n_by_liquidity is not None:
        # A corrected volume or close for any member can move another name across
        # the daily liquidity cutoff, even if that other name has no late bar.
        rank_late_days = (
            p.with_columns(late)
            .select(
                "si",
                pl.col("late")
                .cast(pl.Int8)
                .rolling_max(20, min_samples=1)
                .over("security_id")
                .alias("late"),
            )
            .group_by("si")
            .agg(pl.col("late").max())
            .filter(pl.col("late") == 1)["si"]
            .to_list()
        )
    late_count = (
        d.filter(pl.col("ev"))
        .join(dependencies.select("rid", "si", "late"), on="rid", suffix="_dep")
        .filter(
            (pl.col("late") == 1)
            | pl.col("si_dep").is_in(spy_days)
            | pl.col("si_dep").is_in(rank_late_days)
        )
        .height
    )

    stops = _stops_frame(stop_reads)
    primary = settings.explore.delisting_failure_return

    def _rows_for(values: _ExitValues) -> list[Row]:
        """Every horizon's row with the exits valued under `values`' policy (the
        configured one, or the look's other one); the event set never moves."""
        out: list[Row] = []
        for h in q.horizons:
            y = valued_outcome(d, p, max_si, h, q.outcome, spy_id, stops, values, settings)
            if cost_bp and q.outcome != "vol_change":
                y = y.with_columns(pl.col("y") - cost_bp / 1e4)  # round trip, every row alike
            dh = d.join(y, on="rid").drop_nulls("y")
            # #4169: an outcome window holding a listed bad price has a fake return
            dh = dh.filter(pl.col("jsi").is_null() | (pl.col("jsi") - pl.col("si") > h))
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
            row = _row(dh, h, q.comparison_kind is not None, settings.explore.eras)
            ev_h = dh.filter(pl.col("ev"))
            row = replace(
                row,
                delisted=int(ev_h["dl"].sum()),
                stopped_no_record=int(ev_h["nr"].sum()),
                comparison_delisted=int(dh.filter(pl.col("cmp"))["dl"].sum()),
                unclassified=unclassified.join(y.drop_nulls("y"), on="rid").height,
            )
            out.append(row)
        return out

    values = _ExitValues(stop_reads, settings)
    rows = _rows_for(values)
    # #3831: a forward-return look is also valued under the other frozen delisting policy
    # (failure_v1 and severe_v1). It is part of the SAME look, not a second one: no extra
    # plan row, and the event set and the pass still use the configured policy above.
    other = _other_delisting_policy(primary)
    other_notes: list[str] = []
    other_rows: list[Row] | None = None
    if other is not None and q.outcome != "vol_change":
        other_values = _ExitValues(stop_reads, settings, other)
        try:
            other_rows = _rows_for(other_values)
        except QuestionError as err:
            # #3856: the other policy is a caveat, never a refusal. An exit it cannot value
            # keeps its last close there and (with the value of 8 it starts from) the
            # displayed mean is a chance measure, so the line saying so is kept with the
            # caveat's own lines.
            other_notes = [
                f"the other delisting policy ({other}) cannot value every exit; an exit it "
                f"cannot value keeps its last close under it: {err}"
            ]
            other_values = _ExitValues(
                stop_reads, settings, other, last_close_unshocked=True, notes=other_notes
            )
            other_rows = _rows_for(other_values)
        rows = [
            replace(
                r,
                other_policy=other,
                mean_event_other=o.mean_event,
                median_event_other=o.median_event,
                # #3856: a policy can move the comparison while the events stand, so
                # the other policy's comparison comes from its own `other_rows`
                mean_comparison_other=o.mean_comparison,
                median_comparison_other=o.median_comparison,
                diff_other=o.diff,
                t_other=o.t,
                same_date_diff_other=o.same_date_diff,
                same_date_t_other=o.same_date_t,
            )
            for r, o in zip(rows, other_rows, strict=True)
        ]
        other_notes = other_notes + _other_policy_notes(
            other_rows, other, dict(other_values.counts)
        )
    notes = []
    notes.append(f"{edge[1]} {edge[0]} sets the limit; reads stop at the close of {cut}")
    notes.append(jump_note(ld.jump_months))
    notes.append(
        "Event flags and price features use raw bars with splits and dividends effective "
        "and known by each event close; outcomes use prices known by the read limit. "
        f"{late_count} event flags use late bar corrections "
        f"(more than {settings.explore.late_bar_grace_sessions} sessions after the bar)."
        + (
            " For greedy crossings, this dependency count is a conservative upper bound."
            if any(c.name in {"first_crossing_return", "had_event"} for c in q.event)
            else ""
        )
    )
    notes += _exit_notes(rows, primary, dict(values.counts))
    notes += other_notes  # the other policy's caveat lines (and any exit it could not value)
    if revisions is not None:
        notes.append(
            "events with no classification known at the event close are not common stock and "
            "are dropped from this universe (no classification known at the event: "
            + ", ".join(f"h{r.horizon} {r.unclassified}" for r in rows)
            + ")"
        )
    return Result(
        q.name,
        q.outcome,
        rows,
        boundary,
        cut,
        (p["session"].min(), cut),  # type: ignore[arg-type]
        notes,
        other,
        other_notes,
    )


def classes_as_of_event(d: pl.DataFrame, revisions: pl.DataFrame) -> pl.DataFrame:
    """`d` with `stype` and `sic`: the latest classification revision with `known_at` at or
    before the close of each row's own session (null when none is known by then)."""
    rev = revisions.select(
        "security_id",
        pl.col("security_type").alias("stype"),
        "sic",
        pl.col("known_at").dt.convert_time_zone("UTC").dt.cast_time_unit("us").alias("rev_at"),
    ).sort("rev_at")
    left = d.with_columns(pl.col("cl").dt.cast_time_unit("us")).sort("cl")
    return left.join_asof(
        rev, left_on="cl", right_on="rev_at", by="security_id", check_sortedness=False
    )


def _classified_as_of_event(
    d: pl.DataFrame, revisions: pl.DataFrame
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """`d` kept to the rows whose name was `common` by the close of the row's own session
    (the latest classification revision with `known_at` at or before it), and the `rid`s
    of the event rows with no revision known by then at all."""
    typed = classes_as_of_event(d, revisions)
    unknown = typed.filter(pl.col("ev") & pl.col("stype").is_null()).select("rid")
    common = typed.filter(pl.col("stype") == "common").drop("stype", "sic", "rev_at")
    return common, unknown


def _exit_notes(rows: list[Row], policy: str, counts: dict[str, int]) -> list[str]:
    """The delisting-exit lines of a result: how many events were affected."""
    per = ", ".join(
        f"h{r.horizon} delisted {r.delisted} (comparison {r.comparison_delisted}) / "
        f"bars stop with no delisting record {r.stopped_no_record}"
        for r in rows
    )
    out = [
        f"events exiting after their name's last bar ({per}): a delisted name exits at its "
        f"last close times the delisting value (policy {policy}), valued from everything "
        "known by the read limit; a name whose bars stop with no delisting record by then "
        "keeps its last close"
    ]
    if counts:
        out.append(
            "delisting valuation: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
        )
    return out


def _other_delisting_policy(policy: DelistingFailureReturn) -> DelistingFailureReturn | None:
    """The other of the two frozen forward-return policies a look also reports (#3831).

    `none` is the last-close convention, not one of the pair, so it has no other."""
    if policy == "failure_v1":
        return "severe_v1"
    if policy == "severe_v1":
        return "failure_v1"
    return None


def jump_note(n: int) -> str:
    """The jump guard's per-run line (#4169): the listed name-months it dropped."""
    return (
        f"jump guard: {n} name-months on the audited exclusion list dropped (events in them "
        "or in a trailing window are left out; a data-quality exclusion, not a signal)"
    )


def _bp(x: float | None) -> str:
    return "n/a" if x is None or x != x else f"{x * 1e4:+.1f}bp"


def _t(x: float | None) -> str:
    return "n/a" if x is None or x != x else f"{x:.2f}"


def _other_policy_notes(rows: list[Row], policy: str, counts: dict[str, int]) -> list[str]:
    """The caveat lines for the same look valued under the other delisting policy (#3831).

    The comparison and the difference are listed too: with `all_other` a comparison name
    can delist after the last event finished, so the policy moves them while the event
    mean stands still; hiding them would hide the only thing the policy changed."""
    heads = "; ".join(_other_policy_head(r) for r in rows)
    out = [
        f"the same look valued under the other delisting policy ({policy}), as a caveat "
        f"(same units as the table): {heads}; the events, the counts above and the pass use "
        "the configured policy"
    ]
    if counts:
        out.append(
            f"the other policy ({policy}) delisting valuation: "
            + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
        )
    return out


def _other_policy_head(r: Row) -> str:
    """One horizon's line under the other policy: the event, the comparison and the diff."""
    if r.comparison_n:
        out = (
            f"h{r.horizon} event mean {_bp(r.mean_event)} comparison mean "
            f"{_bp(r.mean_comparison)} difference {_bp(r.diff)} t {_t(r.t)}"
        )
    else:
        out = f"h{r.horizon} mean {_bp(r.mean_event)}"
    return f"{out} same-date difference {_bp(r.same_date_diff)} t {_t(r.same_date_t)}"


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
    sd_se_out: float | None = None
    sd_clusters = 0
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
            sd, sd_se, sd_clusters = stats.cluster_mean(dd, per["blk"].to_list())
            sd_se_out = sd_se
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
        same_date_se=sd_se_out,
        same_date_clusters=sd_clusters,
    )


def _era_diffs(per: pl.DataFrame, eras: list[tuple[date, date]]) -> tuple[float | None, ...]:
    """Mean same-date difference over the dates inside each era (None with no dates)."""
    out: list[float | None] = []
    for lo, hi in eras:
        sub = per.filter((pl.col("session") >= lo) & (pl.col("session") <= hi))
        out.append(None if sub.is_empty() else float((sub["true"] - sub["false"]).mean()))  # type: ignore[arg-type]
    return tuple(out)
