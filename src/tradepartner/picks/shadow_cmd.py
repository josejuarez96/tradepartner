"""Records-only shadow state files and the read-only daily price edge (#3894)."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path

import duckdb

from tradepartner.calendar import all_sessions, last_completed_session, next_session, session_open
from tradepartner.config import Settings
from tradepartner.discovery.records import _append, verified_rows
from tradepartner.picks import journal, record, shadow
from tradepartner.picks.commands import load_series, picks_dir
from tradepartner.picks.journal_exec_cmd import session_cutoff
from tradepartner.picks.rules import PicksConfig
from tradepartner.picks.score import Market, simulate


def point_in_time_market(
    days: Sequence[date],
    names: Sequence[str],
    now: datetime,
    load: Callable[[date, datetime], Market],
) -> Market:
    """Take only each session's facts from a read with that session's own cutoff."""
    opens: dict[str, dict[date, float]] = {t: {} for t in names}
    closes: dict[str, dict[date, float]] = {t: {} for t in names}
    dividends: dict[str, dict[date, float]] = {t: {} for t in names}
    splits: dict[str, dict[date, float]] = {t: {} for t in names}
    delisted: dict[str, tuple[date, bool]] = {}
    for day in days:
        one = load(day, session_cutoff(day, now))
        for t in names:
            for source, dest in (
                (one.opens, opens),
                (one.closes, closes),
                (one.dividends, dividends),
                (one.splits, splits),
            ):
                value = source.get(t, {}).get(day)
                if value is not None and math.isfinite(value) and value > 0:
                    dest[t][day] = value
            end = one.delisted.get(t)
            if end is not None and end[0] <= day:
                delisted[t] = end
    return Market(opens, closes, dividends, splits, delisted)


def _risk(
    rows: Sequence[Mapping[str, object]], book: str, now: datetime
) -> dict[date, dict[str, float]]:
    """List-time volatility rows whose timestamp precedes the next entry open."""
    out: dict[date, dict[str, float]] = {}
    for row in rows:
        if row.get("row") != "risk_at_list" or row.get("book") != book:
            continue
        day = date.fromisoformat(str(row["list_date"]))
        known = datetime.fromisoformat(str(row["known_at"]))
        if known > min(now, session_open(next_session(day))):
            continue
        names = row.get("names")
        if not isinstance(names, list):
            continue
        out[day] = {}
        for item in names:
            if isinstance(item, dict) and isinstance(item.get("symbol"), str):
                vol = item.get("vol")
                if isinstance(vol, (int, float)) and math.isfinite(vol) and vol > 0:
                    out[day][item["symbol"]] = float(vol)
    return out


def _real_equity(
    rows: Sequence[Mapping[str, object]], through: date, now: datetime
) -> dict[date, float]:
    out: dict[date, float] = {}
    for row in rows:
        if row.get("row") != journal.SNAPSHOT:
            continue
        session = date.fromisoformat(str(row["session"]))
        equity = row.get("equity")
        known = datetime.fromisoformat(str(row["known_at"]))
        if (
            session <= through
            and known <= now
            and isinstance(equity, (int, float))
            and math.isfinite(equity)
            and equity > 0
        ):
            out[session] = float(equity)
    return out


def _write_state(
    directory: Path,
    variant: str,
    book: str,
    at: datetime,
    equity: Mapping[date, float],
    cash: Mapping[date, float],
    shares: Mapping[date, Mapping[str, float]],
) -> int:
    """Append only sessions that are absent from this variant's separate state file."""
    path = directory / f"shadow_{variant}.jsonl"

    class AlreadyWritten(Exception):
        pass

    def check(rows: list[dict[str, object]], session: str) -> None:
        if any(r.get("variant") != variant or r.get("book") != book for r in rows):
            raise ValueError(f"{path.name}: wrong book or variant")
        if any(r.get("session") == session for r in rows):
            raise AlreadyWritten

    prior = verified_rows(path)
    check(prior, "")
    existing = {str(r["session"]) for r in prior}
    added = 0
    for day in sorted(equity):
        if day.isoformat() in existing:
            continue
        row: dict[str, object] = {
            "book": book,
            "variant": variant,
            "session": day.isoformat(),
            "known_at": at.astimezone(UTC).isoformat(),
            "facts_known_by": session_cutoff(day, at).isoformat(),
            "equity": equity[day],
            "cash": cash[day],
            "positions": shares[day],
        }
        try:
            _append(path, row, partial(check, session=day.isoformat()))
            added += 1
        except AlreadyWritten:
            pass
    return added


def run_book(s: Settings, book: str, at: datetime, *, report: bool = False) -> str:
    """Score and record each shadow book; use no broker, model or store writer."""
    cfg = PicksConfig().select(book)
    directory = picks_dir(s, cfg)
    lists = [
        x
        for x in record.stored_lists(directory)
        if x.known_at is not None and x.known_at <= min(at, session_open(next_session(x.list_date)))
    ]
    if not lists:
        return f"{book}: no stored lists"
    through = last_completed_session(at)
    days = [d for d in all_sessions() if next_session(lists[0].list_date) <= d <= through]
    if not days:
        return f"{book}: no completed entry session"
    rows = journal.rows(directory)
    names = sorted({p.ticker for x in lists for p in x.picks})
    with duckdb.connect(s.store.path, read_only=True) as conn:
        market = point_in_time_market(
            days, names, at, lambda day, cutoff: load_series(conn, names, day, cutoff)
        )
    plans = shadow.build_plans(
        lists, _risk(rows, book, at), market, days, cfg.profile.max_hold_sessions
    )
    real = _real_equity(rows, through, at)
    lines: list[str] = []
    for variant in shadow.VARIANTS:
        scored = simulate(plans[variant], market, days, cfg.start_cash, cfg.book_cost_bp)
        added = _write_state(
            directory, variant, book, at, scored.equity, scored.cash_by_day, scored.shares_by_day
        )
        line = f"{variant}: {added} session(s) added"
        if report:
            paired = shadow.paired_report(real, scored.equity)
            mean = (
                "n/a"
                if paired.mean_daily_difference is None
                else f"{paired.mean_daily_difference:.6f}"
            )
            se = "n/a" if paired.standard_error is None else f"{paired.standard_error:.6f}"
            line += f", paired daily return difference {mean}, SE {se}, n={paired.n}"
        lines.append(line)
    return f"{book}: " + "; ".join(lines)


def nightly_step(s: Settings, clock: Callable[[], datetime], book: str) -> str:
    """Best-effort record step: shadow trouble never fails discovery nightly."""
    try:
        return run_book(s, book, clock())
    except Exception as exc:
        return f"{book}: shadow skipped ({type(exc).__name__}: {str(exc)[:120]})"
