"""Records-only shadow books: the read-only price edge and each variant's own file (#3894).

`run_book` reads the book's stored lists, its journal (`risk_at_list` and snapshot rows)
and the store read-only, scores every variant in `shadow.VARIANTS` and appends the new
sessions to that variant's own hash-chained file `shadow_<variant>.jsonl` in the book's
records folder. It never writes the store, never calls a broker or a model, and never
touches the real book's files.
"""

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
from tradepartner.picks.journal_risk import RISK
from tradepartner.picks.record import RecordError
from tradepartner.picks.rules import PickList, PicksConfig, Refused
from tradepartner.picks.score import Market, Rebalance, simulate


def names_by_day(
    plans: Mapping[str, Sequence[Rebalance]], days: Sequence[date]
) -> dict[date, set[str]]:
    """The names any plan targets on each day or targeted at its last rebalance before it
    (what a variant can hold or trade that day)."""
    out: dict[date, set[str]] = {d: set() for d in days}
    for plan in plans.values():
        by_day = {r.session: set(r.weights) for r in plan}
        held: set[str] = set()
        for d in days:
            out[d] |= held  # a holding sold at today's open needs today's open
            held = by_day.get(d, held)
            out[d] |= held
    return out


def point_in_time_market(
    days: Sequence[date],
    names: Mapping[date, set[str]],
    now: datetime,
    load: Callable[[list[str], date, datetime], Market],
) -> Market:
    """Each session's facts from a read with that session's own cutoff, for the names in
    play that session: a value for another session in a read is dropped, so no variant
    sees a price before the session it belongs to has ended."""
    opens: dict[str, dict[date, float]] = {}
    closes: dict[str, dict[date, float]] = {}
    dividends: dict[str, dict[date, float]] = {}
    splits: dict[str, dict[date, float]] = {}
    delisted: dict[str, tuple[date, bool]] = {}
    for day in days:
        tickers = sorted(names.get(day, ()))
        if not tickers:
            continue
        one = load(tickers, day, session_cutoff(day, now))
        for t in tickers:
            for source, dest in (
                (one.opens, opens),
                (one.closes, closes),
                (one.dividends, dividends),
                (one.splits, splits),
            ):
                value = source.get(t, {}).get(day)
                if value is not None and math.isfinite(value) and value > 0:
                    dest.setdefault(t, {})[day] = value
            end = one.delisted.get(t)
            if end is not None and end[0] <= day and t not in delisted:
                delisted[t] = end
    return Market(opens, closes, dividends, splits, delisted)


def risk_by_list(
    rows: Sequence[Mapping[str, object]], book: str, now: datetime
) -> dict[date, dict[str, float]]:
    """Each list's `risk_at_list` vols, only from a row recorded before that list's entry
    open (and by `now`): a late row cannot change the entry weights."""
    out: dict[date, dict[str, float]] = {}
    for row in rows:
        if row.get("row") != RISK or row.get("book") != book:
            continue
        try:
            day = date.fromisoformat(str(row["list_date"]))
            known = datetime.fromisoformat(str(row["known_at"]))
        except (KeyError, ValueError):
            continue
        if known.tzinfo is None or known > min(now, session_open(next_session(day))):
            continue
        names = row.get("names")
        if not isinstance(names, list):
            continue
        vols: dict[str, float] = {}
        for item in names:
            if isinstance(item, dict) and isinstance(item.get("symbol"), str):
                vol = item.get("vol")
                if isinstance(vol, int | float) and math.isfinite(vol) and vol > 0:
                    vols[item["symbol"]] = float(vol)
        out[day] = vols
    return out


def real_equity(
    rows: Sequence[Mapping[str, object]], through: date, now: datetime
) -> dict[date, float]:
    """The real book's journal snapshot equity by session, as recorded by `now`."""
    out: dict[date, float] = {}
    for row in rows:
        if row.get("row") != journal.SNAPSHOT:
            continue
        try:
            session = date.fromisoformat(str(row["session"]))
            known = datetime.fromisoformat(str(row["known_at"]))
        except (KeyError, ValueError):
            continue
        equity = row.get("equity")
        if (
            session <= through
            and known.tzinfo is not None
            and known <= now
            and isinstance(equity, int | float)
            and math.isfinite(equity)
            and equity > 0
        ):
            out[session] = float(equity)
    return out


def state_path(directory: Path, variant: str) -> Path:
    """The variant's own state file in the book's records folder."""
    return directory / f"shadow_{variant}.jsonl"


class _AlreadyWritten(Exception):
    pass


def write_state(
    directory: Path,
    variant: str,
    book: str,
    at: datetime,
    scored_equity: Mapping[date, float],
    cash: Mapping[date, float],
    shares: Mapping[date, Mapping[str, float]],
    market: Market,
) -> int:
    """Append the sessions absent from the variant's file (one lock per check and append;
    a rerun adds nothing). A held name with no close known for the session is listed under
    `unpriced` (carried at its last close). Raises `RecordError` for a damaged file or a row
    of another book or variant."""
    path = state_path(directory, variant)

    def check(rows: list[dict[str, object]], session: str | None) -> None:
        if any(r.get("variant") != variant or r.get("book") != book for r in rows):
            raise RecordError(f"{path.name}: a row of another book or variant")
        if session is not None and any(r.get("session") == session for r in rows):
            raise _AlreadyWritten

    prior = verified_rows(path)
    check(prior, None)
    existing = {str(r.get("session")) for r in prior}
    added = 0
    for day in sorted(scored_equity):
        if day.isoformat() in existing:
            continue
        held = dict(shares[day])
        row: dict[str, object] = {
            "row": "shadow_state",
            "book": book,
            "variant": variant,
            "session": day.isoformat(),
            "known_at": at.astimezone(UTC).isoformat(),
            "facts_known_by": session_cutoff(day, at).isoformat(),
            "equity": scored_equity[day],
            "cash": cash[day],
            "positions": held,
            "unpriced": sorted(t for t in held if day not in market.closes.get(t, {})),
        }
        try:
            _append(path, row, partial(check, session=day.isoformat()))
            added += 1
        except _AlreadyWritten:
            pass
    return added


def _fmt(x: float | None) -> str:
    return "n/a" if x is None else f"{x:+.6f}"


def _paired(label: str, base: Mapping[date, float], other: Mapping[date, float]) -> str:
    p = shadow.paired_report(base, other)
    return f"{label} mean {_fmt(p.mean_daily_difference)} SE {_fmt(p.standard_error)} n={p.n}"


def _known_lists(directory: Path, at: datetime) -> tuple[list[PickList], int]:
    """Stored lists recorded before their entry open (and by `at`), and how many were not:
    a list stored after its entry open could not have been traded at that open."""
    stored = record.stored_lists(directory)
    kept = [
        x
        for x in stored
        if x.known_at is not None and x.known_at <= min(at, session_open(next_session(x.list_date)))
    ]
    return kept, len(stored) - len(kept)


def run_book(s: Settings, book: str, at: datetime, *, report: bool = False) -> str:
    """Score every shadow variant of `book` and append its new sessions to its own file; with
    `report`, each variant's paired daily return difference against the real book's journal
    equity and against the equal control (mean, standard error, n). No variant is ranked.
    Raises `Refused` for an unknown book, a missing store or a damaged record."""
    cfg = PicksConfig().select(book)
    directory = picks_dir(s, cfg)
    try:
        return _run(s, cfg, book, directory, at, report)
    except RecordError as err:
        raise Refused(f"{book}: shadow: {err}") from None


def _run(
    s: Settings, cfg: PicksConfig, book: str, directory: Path, at: datetime, report: bool
) -> str:
    lists, late = _known_lists(directory, at)
    note = f" ({late} list(s) stored after their entry open left out)" if late else ""
    if not lists:
        return f"{book}: no stored lists known before their entry open{note}"
    through = last_completed_session(at)
    first = next_session(lists[0].list_date)
    days = [d for d in all_sessions() if first <= d <= through]
    if not days:
        return f"{book}: no completed entry session yet{note}"
    if not Path(s.store.path).exists():
        raise Refused(f"{book}: no store at {s.store.path}")
    rows = journal.rows(directory)
    risk = risk_by_list(rows, book, at)
    max_hold = cfg.profile.max_hold_sessions
    # the names in play depend on the lists and exits; exits only drop names, so the
    # price-free plans (no stated exit fires) name every one any variant can hold
    blank = Market({}, {}, {}, {}, {})
    in_play = names_by_day(shadow.build_plans(lists, risk, blank, days, max_hold), days)
    with duckdb.connect(s.store.path, read_only=True) as conn:

        def load(tickers: list[str], day: date, cutoff: datetime) -> Market:
            return load_series(conn, tickers, day, cutoff)

        market = point_in_time_market(days, in_play, at, load)
    plans = shadow.build_plans(lists, risk, market, days, max_hold)
    real = real_equity(rows, through, at)
    with_risk = sum(1 for x in lists if x.list_date in risk)
    lines = [
        f"{book}: shadow books over {len(lists)} list(s){note}, {days[0]} to {days[-1]}, "
        f"{cfg.book_cost_bp:g} bp per traded dollar; risk_at_list for {with_risk} list(s)"
    ]
    scored = {
        v: simulate(plans[v], market, days, cfg.start_cash, cfg.book_cost_bp)
        for v in shadow.VARIANTS
    }
    for variant in shadow.VARIANTS:
        sc = scored[variant]
        added = write_state(
            directory, variant, book, at, sc.equity, sc.cash_by_day, sc.shares_by_day, market
        )
        line = f"  {variant}: {added} session(s) added"
        if report:
            line += "; " + _paired("vs real book", real, sc.equity)
            if variant != "equal":
                line += "; " + _paired("vs equal control", scored["equal"].equity, sc.equity)
        lines.append(line)
    if report:
        lines.append(
            "  shadow minus base daily return; no variant is ranked or promoted on its record. "
            "The real book is its journal equity (broker fills); the shadows fill at the "
            "stored open with the score's cost haircut."
        )
    return "\n".join(lines)


def nightly_step(s: Settings, clock: Callable[[], datetime], book: str) -> str:
    """Best-effort record step: shadow trouble is one line, never a failed nightly."""
    try:
        return run_book(s, book, clock())
    except Exception as exc:
        return f"{book}: shadow skipped ({type(exc).__name__}: {str(exc)[:120]})"
