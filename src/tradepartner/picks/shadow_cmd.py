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
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path

import duckdb

from tradepartner.calendar import all_sessions, last_completed_session, next_session, session_open
from tradepartner.config import Settings
from tradepartner.discovery.records import append, verified_rows
from tradepartner.picks import journal, record, shadow
from tradepartner.picks.commands import load_series, picks_dir, resolve_ids
from tradepartner.picks.journal_exec_cmd import session_cutoff
from tradepartner.picks.journal_risk import RISK
from tradepartner.picks.reconcile import NEW_YORK
from tradepartner.picks.record import RecordError
from tradepartner.picks.rules import PickList, PicksConfig, Refused
from tradepartner.picks.score import Market, Rebalance, ResumedState, simulate
from tradepartner.store.asof import live_actions_as_of
from tradepartner.store.db import open_read_only


def first_sessions(plans: Mapping[str, Sequence[Rebalance]]) -> dict[str, date]:
    """Each name's first session in any plan: it is resolved to a security on that day only,
    as the real score does, so a reused ticker never joins another issuer's prices."""
    out: dict[str, date] = {}
    for plan in plans.values():
        for rb in plan:
            for t in rb.weights:
                out[t] = min(out.get(t, rb.session), rb.session)
    return out


#: (session, open, close, known_at) revisions of one security's daily bars
Revision = tuple[date, float | None, float | None, datetime]


def as_known_by_session(
    revisions: Sequence[Revision], at: datetime
) -> tuple[dict[date, float], dict[date, float]]:
    """Each session's open and close from the latest revision known by that session's own
    cutoff (`session_cutoff`): a revision stored after the session ended never counts."""
    best: dict[date, tuple[datetime, float | None, float | None]] = {}
    for session, open_, close, known in revisions:
        known = known if known.tzinfo is not None else known.replace(tzinfo=UTC)
        if known > session_cutoff(session, at):
            continue
        if session not in best or known >= best[session][0]:
            best[session] = (known, open_, close)
    opens: dict[date, float] = {}
    closes: dict[date, float] = {}
    for session, (_, open_, close) in best.items():
        if open_ is not None and math.isfinite(open_) and open_ > 0:
            opens[session] = open_
        if close is not None and math.isfinite(close) and close > 0:
            closes[session] = close
    return opens, closes


def seen_session(known: datetime, sessions: Sequence[date]) -> date:
    """The first session by whose end (midnight New York) a fact known at `known` was in."""
    day = known.astimezone(NEW_YORK).date()
    return day if day in sessions else next_session(day)


def load_market(
    conn: duckdb.DuckDBPyConnection, first: Mapping[str, date], since: date, at: datetime
) -> tuple[
    Market,
    dict[str, dict[date, date]],
    dict[str, dict[date, datetime]],
]:
    """The shadow books' prices for every name from `since`: opens and closes as known by
    each session's end; dividends, splits and delistings as known at `at` (the accounting
    the real score uses); and, for decisions, the session each split was first known by.

    A split is read as of `at` (so a later revision of its ratio reaches the shares' basis),
    but for an exit decision it counts only from the session by whose end it was known
    (`split_seen`). A revised split therefore shapes exit decisions only from the revision's
    own `known_at`: a price clause across it is left unchecked until then, as in the journal.

    The third result maps ticker -> split or dividend ex-date -> the `known_at` of the row
    read: a resumed run uses it to catch a split or dividend learned after the last stored
    session, which a full recompute would have applied on its ex-date. Delistings are left
    out: the full run reads them as of `at` on every resume, so they cannot leave a stored
    holding stale.
    """
    names = sorted(first)
    acct = load_series(conn, names, since, at, resolve_on=dict(first))
    sessions = all_sessions()
    opens: dict[str, dict[date, float]] = {}
    closes: dict[str, dict[date, float]] = {}
    split_seen: dict[str, dict[date, date]] = {}
    action_known: dict[str, dict[date, datetime]] = {}
    for t in names:
        ids = resolve_ids(conn, t, first[t], at)
        if not ids:
            continue
        rows = conn.execute(
            "SELECT session, open, close, known_at FROM prices_daily WHERE security_id = ? "
            "AND known_at <= ? AND session >= ?",
            [ids[0], at, since],
        ).fetchall()
        opens[t], closes[t] = as_known_by_session(rows, at)
        for r in live_actions_as_of(conn, at, ids[:1]).iter_rows(named=True):
            if r["action_type"] not in ("split", "dividend") or r["ex_date"] < since:
                continue
            known = r["known_at"]
            known = known if known.tzinfo is not None else known.replace(tzinfo=UTC)
            action_known.setdefault(t, {})[r["ex_date"]] = known
            if r["action_type"] == "split":
                split_seen.setdefault(t, {})[r["ex_date"]] = max(
                    r["ex_date"], seen_session(known, sessions)
                )
    market = Market(opens, closes, acct.dividends, acct.splits, acct.delisted)
    return market, split_seen, action_known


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


_FAR = datetime(9999, 1, 1, tzinfo=UTC)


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
    """Append the sessions absent from the variant's file whose day has ended in New York
    (one lock per check and append; a rerun adds nothing; a session run before its
    midnight is written by a later run, never early and frozen). A held name with no close
    known for the session is listed under `unpriced` (carried at its last close). Raises
    `RecordError` for a damaged file or a row of another book or variant."""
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
        if day.isoformat() in existing or session_cutoff(day, at) < session_cutoff(day, _FAR):
            continue  # written, or the session's evening (its bars) is not over yet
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
            append(path, row, partial(check, session=day.isoformat()))
            added += 1
        except _AlreadyWritten:
            pass
    return added


def _positions(row: Mapping[str, object]) -> dict[str, float]:
    """The held shares of a stored shadow row (`positions`), a ticker -> quantity map."""
    held = row.get("positions")
    if not isinstance(held, dict):
        return {}
    return {str(t): float(q) for t, q in held.items() if isinstance(q, int | float)}


def resume_state(
    directory: Path,
    variant: str,
    market: Market,
    days: Sequence[date],
    action_known: Mapping[str, Mapping[date, datetime]],
) -> tuple[date | None, ResumedState | None]:
    """The holding at the end of the variant's last stored session, to continue from the
    next session; `(None, None)` when the variant's file is empty (start fresh).

    The held shares and cash are the last stored row's. Each held name's mark is its latest
    close on or before that session; a name held with no close since it re-entered takes the
    open at the start of its current unbroken holding run, as the full run's mark would be.

    Returns `(through, None)` when resuming cannot match a full recompute: a held name has a
    split or dividend ex-dated on or before `through` whose row (`action_known`) was known
    only after the last stored row's `known_at`. A full run would apply that action on its
    ex-date; a resumed one loops only over later sessions, so the caller must recompute.
    Any name counts, held or not: a late dividend on an exited name changes the cash a full
    run carries into later sessions.
    """
    path = state_path(directory, variant)
    if not path.exists():
        return None, None
    prior = verified_rows(path)
    if not prior:
        return None, None
    ordered = sorted(prior, key=lambda r: str(r.get("session")))
    last = ordered[-1]
    through = date.fromisoformat(str(last["session"]))
    held = _positions(last)
    written_at = datetime.fromisoformat(str(last["known_at"]))
    for t in action_known:  # held or not: a late action on an exited name shifts its cash
        for ex, known in action_known[t].items():
            if ex <= through and known > written_at:
                return through, None  # a split or dividend learned after the stored row
    marks: dict[str, float] = {}
    for t in held:
        entered: date | None = None
        for r in reversed(ordered):  # back to the start of its current unbroken holding run
            if t not in _positions(r):
                break
            entered = date.fromisoformat(str(r["session"]))
        if entered is None:
            continue
        marked = [d for d in days if entered <= d <= through and d in market.closes.get(t, {})]
        if marked:
            mark_day, mark = marked[-1], market.closes[t][marked[-1]]
        elif entered in market.opens.get(t, {}):
            mark_day, mark = entered, market.opens[t][entered]
        else:
            continue
        for ex, ratio in market.splits.get(t, {}).items():
            if ratio and mark_day < ex <= through:
                mark /= ratio  # the full run divides the mark on the ex-date, as `simulate` does
        marks[t] = mark
    return through, ResumedState(float(last["cash"]), held, marks)  # type: ignore[arg-type]


def stored_equity(directory: Path, variant: str) -> dict[date, float]:
    """The variant's already-stored equity by session, for the report's paired series."""
    path = state_path(directory, variant)
    if not path.exists():
        return {}
    return {
        date.fromisoformat(str(r["session"])): float(r["equity"])  # type: ignore[arg-type]
        for r in verified_rows(path)
    }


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
    """Score each variant through `at`. A late split or dividend triggers recomputation
    from the first session, but earlier stored rows remain frozen. Rows after the join
    match a full recompute; the complete recorded history can differ from one.
    """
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
    # every name any variant can hold is on the price-free plans (exits only drop names)
    blank = Market({}, {}, {}, {}, {})
    seen_first = first_sessions(shadow.build_plans(lists, risk, blank, days, max_hold))
    with open_read_only(s) as conn:
        market, split_seen, action_known = load_market(conn, seen_first, days[0], at)
    plans = shadow.build_plans(lists, risk, market, days, max_hold, split_seen)
    real = real_equity(rows, through, at)
    with_risk = sum(1 for x in lists if x.list_date in risk)
    lines = [
        f"{book}: shadow books over {len(lists)} list(s){note}, {days[0]} to {days[-1]}, "
        f"{cfg.book_cost_bp:g} bp per traded dollar; risk_at_list for {with_risk} list(s)"
    ]
    # resume each variant from its last stored session: score and append only the new
    # sessions (a full run on the remaining days gives the same rows as a full recompute,
    # unless a held name's split or dividend was learned after the stored row: recompute then)
    full: dict[str, dict[date, float]] = {}
    for variant in shadow.VARIANTS:
        full[variant] = stored_equity(directory, variant)
        last_day, seed = resume_state(directory, variant, market, days, action_known)
        if last_day is None or seed is None:
            sc = simulate(plans[variant], market, days, cfg.start_cash, cfg.book_cost_bp)
        else:
            new_days = [d for d in days if d > last_day]
            sc = simulate(
                plans[variant], market, new_days, cfg.start_cash, cfg.book_cost_bp, resume=seed
            )
        full[variant].update(sc.equity)
        added = write_state(
            directory, variant, book, at, sc.equity, sc.cash_by_day, sc.shares_by_day, market
        )
        line = f"  {variant}: {added} session(s) added"
        if report:
            line += "; " + _paired("vs real book", real, full[variant])
            if variant != "equal":
                line += "; " + _paired("vs equal control", full["equal"], full[variant])
        lines.append(line)
    if report:
        lines.append(
            "  shadow minus base daily return; no variant is ranked or promoted on its record. "
            "The real book is its journal equity (broker fills); the shadows fill at the "
            "stored open with the score's cost haircut."
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class ShadowNightlyResult:
    detail: str
    ok: bool


def nightly_step_result(
    s: Settings, clock: Callable[[], datetime], book: str
) -> ShadowNightlyResult:
    """Best-effort record step with a structured outcome for the nightly streak."""
    try:
        return ShadowNightlyResult(run_book(s, book, clock()), True)
    except Exception as exc:
        return ShadowNightlyResult(
            f"{book}: shadow skipped ({type(exc).__name__}: {str(exc)[:120]})", False
        )


def nightly_step(s: Settings, clock: Callable[[], datetime], book: str) -> str:
    """Best-effort record step: shadow trouble is one line, never a failed nightly."""
    return nightly_step_result(s, clock, book).detail
