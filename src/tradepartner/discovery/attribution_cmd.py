"""`tradepartner discovery attribution`: the read-only store edge of attribution.

Reads the ledger's resolved rows and the stored prices and fills, all as known at the read
time: a resolution row stamped after it, a bar or fill ingested after it, and a session whose
close has not passed are never read. Rules and arithmetic live in `attribution.py`."""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from datetime import date, datetime
from pathlib import Path

import duckdb

from tradepartner.calendar import next_session, session_close
from tradepartner.config import Settings
from tradepartner.discovery import attribution as at
from tradepartner.picks import ledger as lg
from tradepartner.picks.commands import load_series, picks_dir
from tradepartner.picks.ledger_cmd import _sessions, sector_pool, sectors_of, window_return
from tradepartner.picks.record import RecordError
from tradepartner.picks.rules import PicksConfig, Refused
from tradepartner.picks.score import Market
from tradepartner.store.journal import live_fills_at

SPY = "SPY"


def _avg(
    market: Market, names: Sequence[str], days: Sequence[date], cost_bp: float
) -> float | None:
    """Mean window return of `names`; None unless every name has data (a partial average is
    a different comparison, so the level is dropped instead)."""
    if not names:
        return None
    rets = [window_return(market, t, days, cost_bp)[0] for t in names]
    return (
        None if any(r is None for r in rets) else sum(r for r in rets if r is not None) / len(rets)
    )


def fill_vwap(
    conn: duckdb.DuckDBPyConnection, order_ids: Sequence[str], side: str, now: datetime
) -> float | None:
    """Volume-weighted fill price of the entry-side orders `order_ids`, through the journal's
    as-of reader (`live_fills_at`: superseded fills hidden, nothing known after `now`). None
    when there are no such fills."""
    if not order_ids:
        return None
    sides = dict(
        conn.execute(
            "SELECT client_order_id, side FROM orders WHERE client_order_id IN (SELECT unnest(?)) "
            "AND known_at <= ?",
            [list(order_ids), now],
        ).fetchall()
    )
    fills = live_fills_at(conn, now)
    legs = [
        (float(q), float(px))
        for oid in order_ids
        if sides.get(oid) == side
        for _, q, px in fills.get(oid, [])
    ]
    qty = sum(q for q, _ in legs)
    return sum(q * px for q, px in legs) / qty if qty > 0 else None


def read_rows(
    conn: duckdb.DuckDBPyConnection,
    directory: Path,
    cfg: PicksConfig,
    acfg: at.AttributionConfig,
    now: datetime,
) -> tuple[list[at.Row], dict[str, int]]:
    """Attributed rows for every prediction resolved by `now`, and counts of what was left
    out (unresolved, unattributable)."""
    lcfg = lg.LedgerConfig()
    preds = [p for p in lg.predictions(directory) if p.known_at <= now]
    known = [
        r for r in lg.resolutions(directory) if datetime.fromisoformat(str(r["known_at"])) <= now
    ]
    last = lg.latest_resolution(known)
    replaced = {p.corrects for p in preds if p.corrects}
    live = [p for p in preds if p.id not in replaced]
    done = [p for p in live if last.get(p.id, {}).get("status") == "resolved"]
    left = {"live": len(live), "unresolved": len(live) - len(done), "unattributable": 0}
    ks = sorted(acfg.timing_sessions)

    pool_cache: dict[tuple[date, datetime], dict[str, list[tuple[str, str]]]] = {}

    def sector_peers(p: lg.Prediction) -> list[str]:
        key = (p.asof, p.known_at)
        if key not in pool_cache:
            pool_cache[key] = sector_pool(conn, p.asof, p.known_at, cfg)
        sec = sectors_of(conn, [p.security_id], p.known_at).get(p.security_id, "")
        pool = sorted({t for t, _ in pool_cache[key].get(sec, [])} - {p.ticker})
        rng = random.Random(f"{lcfg.control_seed}|{p.id}")  # the sample resolve used
        return sorted(rng.sample(pool, min(len(pool), lcfg.sector_peers_max)))

    def screen_peers(p: lg.Prediction) -> list[str]:
        if not p.screen:
            return []
        return sorted(
            {
                q.ticker
                for q in live
                if (q.screen, q.screen_version, q.asof) == (p.screen, p.screen_version, p.asof)
                and q.source != "random_control"
                and q.ticker != p.ticker
            }
        )

    members = {p.id: (sector_peers(p), screen_peers(p)) for p in done}
    markets: dict[date, Market] = {}
    for asof in sorted({p.asof for p in done}):
        group = [p for p in done if p.asof == asof]
        wanted = sorted(
            {SPY} | {p.ticker for p in group} | {t for p in group for m in members[p.id] for t in m}
        )
        since = min(lg.exit_session(p.asof, p.horizon)[0] for p in group)
        markets[asof] = load_series(
            conn, wanted, since, now, resolve_on=dict.fromkeys(wanted, asof)
        )

    rows: list[at.Row] = []
    for p in done:
        entry, exit_ = lg.exit_session(p.asof, p.horizon)
        market, (sec, scr) = markets[p.asof], members[p.id]
        days = _sessions(entry, exit_)
        pick = window_return(market, p.ticker, days, cfg.book_cost_bp)[0]
        spy = _avg(market, [SPY], days, cfg.book_cost_bp)
        if pick is None or spy is None:
            left["unattributable"] += 1
            continue
        claimed = {"SPY": [SPY], "sector": sec, "same_screen": scr}[p.comparison]
        sign = -1.0 if p.direction == "short" else 1.0
        timing: dict[int, float | None] = {}
        reach = _sessions(entry, entry)
        while len(reach) < max([p.horizon, *ks]):
            reach.append(next_session(reach[-1]))
        for k in ks:
            window = reach[:k]
            if session_close(window[-1]) > now:  # that session had not closed at read time
                timing[k] = None
                continue
            a, b = (window_return(market, p.ticker, window, cfg.book_cost_bp)[0],
                    _avg(market, claimed, window, cfg.book_cost_bp))  # fmt: skip
            timing[k] = None if a is None or b is None else sign * (a - b)
        execution = None
        if p.traded and p.order_ids:
            vwap = fill_vwap(conn, p.order_ids, "sell" if p.direction == "short" else "buy", now)
            nxt = market.opens.get(p.ticker, {}).get(entry)
            if vwap is not None and nxt:
                execution = -sign * (vwap / nxt - 1.0)
        rows.append(
            at.attribute_one(
                p,
                pick,
                spy,
                _avg(market, sec, days, cfg.book_cost_bp),
                _avg(market, scr, days, cfg.book_cost_bp),
                timing=timing,
                execution=execution,
            )
        )
    return rows, left


def _f(x: float | None, spec: str = "+.4f") -> str:
    return "n/a" if x is None else format(x, spec)


def _m(m: at.Mean | None, floor: int = 1) -> str:
    if m is not None and m.n < floor:
        return f"n/a (only {m.n} rows, below {floor})"
    return "n/a" if m is None else f"{m.mean:+.4f} (se {_f(m.se, '.4f')}, n={m.n})"


def render(
    rows: Sequence[at.Row],
    left: dict[str, int],
    acfg: at.AttributionConfig,
    book: str,
    now: datetime,
) -> list[str]:
    """The report lines. Numbers only; hotspots are questions, not findings."""
    groups, held = at.attribute(rows, acfg)
    out = [
        f"attribution {book} as of {now.date()}: {left['live']} predictions, "
        f"{len(rows)} attributed, {left['unresolved']} not resolved by now, "
        f"{left['unattributable']} without price data",
        f"parts are direction-adjusted returns over the horizon and sum to the total row by row; "
        f"a group prints at n >= {acfg.min_group_n}, and so does each part's mean (a part "
        f"averages the rows that have that level, so means of a mixed group need not add up)",
        "forecast: market | sector vs market | screen vs sector | pick vs screen (a missing level "
        "is skipped and the step spans it, named so)",
        "falsifier fired: n/a (sell conditions are free text, not machine-checkable yet)",
    ]
    for g in groups:
        out.append(f"{g.tag} = {lg.inert(g.value, 24)}: n={g.n} total {_m(g.total)}")
        out.append("  forecast quality")
        for label, m in g.forecast.items():
            out.append(f"    {label:<20} {_m(m, acfg.min_group_n)}")
        if g.timing:
            out.append(
                "  timing (excess after k sessions): "
                + "; ".join(f"{k}: {_m(m, acfg.min_group_n)}" for k, m in g.timing.items())
            )
        out.append(
            "  decision quality (fill vs next open, traded rows): "
            f"{_m(g.execution, acfg.min_group_n)}"
        )
    if held:
        out.append(
            "held back below the floor (groups): "
            + ", ".join(f"{k}={v}" for k, v in sorted(held.items()))
        )
    spots = at.hotspots(groups, acfg)
    out.append("hotspots for the researcher (large part against its se; questions, not findings)")
    out += [
        f"  {h.tag}={lg.inert(h.value, 24)} {h.part}: {h.mean:+.4f} t={h.t:+.1f} n={h.n}"
        for h in spots
    ]
    if not spots:
        out.append("  none (no group has reached the floor)")
    return out


def attribution_report(
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str,
) -> None:
    """Print attribution of the book's resolved predictions (read only)."""
    s, now = settings(), clock()
    cfg, acfg = PicksConfig().select(book), at.AttributionConfig()
    directory = picks_dir(s, cfg)
    try:
        if not (directory / lg.PREDICTIONS).exists():
            raise Refused("no predictions yet")
        if not Path(s.store.path).exists():
            raise Refused(f"no store at {s.store.path}")
        with duckdb.connect(s.store.path, read_only=True) as conn:
            rows, left = read_rows(conn, directory, cfg, acfg, now)
    except RecordError as err:
        raise Refused(f"refused: {err}") from None
    for line in render(rows, left, acfg, book, now):
        out(line)
