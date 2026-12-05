"""The Desk page's numbers and wording, shared by the page and `picks summary`.

Everything here reads the pick book's records and the store through the public functions
of `tradepartner.picks` and computes through `picks.score`; nothing is written. Text from
the records (tickers, reasons) is carried as plain strings and never formatted into
markup: the page draws it with `st.text` and `st.dataframe` only.

A book id is a parameter. With no ids given, every book found in the records is shown:
the pick book's own directory (`PicksConfig.book_id`) when it holds lists, plus any
sub-directory of it that does (the sub-directory name is the book id).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb

from tradepartner.calendar import next_session
from tradepartner.config import Settings
from tradepartner.picks import record
from tradepartner.picks.commands import load_series, picks_dir, prepare_scoring
from tradepartner.picks.pack import Holding
from tradepartner.picks.rules import PickList, PicksConfig, Refused, effective_targets
from tradepartner.picks.score import (
    Rebalance,
    Scored,
    beta,
    daily_returns,
    max_drawdown,
    percentile,
    simulate,
)

#: Tables whose latest `known_at` shows how fresh each source is (missing ones are skipped).
SOURCE_TABLES = ("prices_daily", "corporate_actions", "delistings", "rates")


@dataclass(frozen=True)
class Stat:
    """One return line: a name, its total return and its max drawdown (None when unpriced)."""

    name: str
    ret: float | None
    drawdown: float | None


@dataclass(frozen=True)
class HoldingRow:
    """One current holding as the page shows it."""

    ticker: str
    weight: float
    entry: date
    ret: float
    reason: str


@dataclass(frozen=True)
class SourceAge:
    """The latest `known_at` of one source and its age in days at `now`."""

    source: str
    latest: datetime | None
    age_days: float | None


@dataclass(frozen=True)
class BookView:
    """Everything the Desk shows for one book."""

    book_id: str
    start: date
    last: date
    n_lists: int
    book: Stat
    benchmarks: tuple[Stat, ...]
    beta: float | None
    turnover: float | None
    beats: int | None
    draws: int
    chart: dict[str, list[tuple[date, float]]]
    holdings: tuple[HoldingRow, ...]
    buys: tuple[str, ...]
    sells: tuple[str, ...]
    latest_list: date
    sources: tuple[SourceAge, ...]


def discover_books(directory: Path, default_id: str) -> dict[str, Path]:
    """Book id -> records directory for every book that holds lists."""
    found: dict[str, Path] = {}
    if (directory / record.LISTS).exists():
        found[default_id] = directory
    if directory.is_dir():
        for sub in sorted(directory.iterdir()):
            if sub.is_dir() and (sub / record.LISTS).exists():
                found[sub.name] = sub
    return found


def _stat(name: str, scored: Scored | None, cash: float) -> Stat:
    if scored is None or not scored.equity:
        return Stat(name, None, None)
    values = [scored.equity[d] for d in sorted(scored.equity)]
    return Stat(name, values[-1] / cash - 1, max_drawdown(values))


def _changes(lists: Sequence[PickList]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    now = {p.ticker for p in lists[-1].picks}
    before = {p.ticker for p in lists[-2].picks} if len(lists) > 1 else set()
    return tuple(sorted(now - before)), tuple(sorted(before - now))


def source_ages(conn: duckdb.DuckDBPyConnection, now: datetime) -> tuple[SourceAge, ...]:
    """Latest `known_at` per source table at or before `now`."""
    out: list[SourceAge] = []
    for table in SOURCE_TABLES:
        try:
            row = conn.execute(
                f"SELECT max(known_at) FROM {table} WHERE known_at <= ?", [now]
            ).fetchone()
        except duckdb.CatalogException:
            out.append(SourceAge(table, None, None))
            continue
        latest = row[0] if row else None
        age = None if latest is None else (now - latest.astimezone(UTC)).total_seconds() / 86400
        out.append(SourceAge(table, latest, age))
    return tuple(out)


def _holding_rows(
    held: Sequence[Holding], entered: Sequence[PickList], max_hold: int | None
) -> tuple[HoldingRow, ...]:
    """Weights come from the last list already entered (under the book's hold limit), never
    from a list stored for the next open."""
    weight = effective_targets(entered, max_hold)[-1] if entered else {}
    return tuple(
        HoldingRow(h.ticker, weight.get(h.ticker, 0.0), h.entry_date, h.ret, h.reason)
        for h in held
        if h.ret is not None  # the dashboard shows priced holdings only
    )


def _view(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    cfg: PicksConfig,
    book_id: str,
    lists: list[PickList],
    now: datetime,
) -> BookView | None:
    """Score one book as `picks report` does (`cfg` is selected to the book): its hold limit
    and cost, names resolved as of their first session, point-in-time control universes and
    borrow limits all come from `prepare_scoring`."""
    from tradepartner.picks import pack_cmd  # holdings on the report's adjusted basis

    try:
        sc = prepare_scoring(conn, cfg, lists, now)
    except Refused:
        return None
    plan, market, days, paths = sc.plan, sc.market, sc.days, sc.paths
    cost_bp = cfg.book_cost_bp

    def run(p: list[Rebalance]) -> Scored:
        return simulate(p, market, days, cfg.start_cash, cost_bp)

    book = run(plan)
    bench: dict[str, Scored | None] = {}
    for name in cfg.benchmarks:
        ok = name in market.closes and plan[0].session in market.opens.get(name, {})
        bench[name] = run([Rebalance(plan[0].session, {name: 1.0})]) if ok else None
    first = bench.get(cfg.benchmarks[0]) if cfg.benchmarks else None
    mine = daily_returns(book.equity)
    theirs = daily_returns(first.equity) if first else {}
    shared = sorted(set(mine) & set(theirs))
    b = beta([mine[d] for d in shared], [theirs[d] for d in shared])
    final = list(book.equity.values())[-1]
    finals = [list(run(p).equity.values())[-1] for p in paths]
    beats = round(percentile(final, finals) * len(finals)) if finals else None
    series: dict[str, list[tuple[date, float]]] = {
        book_id: [(d, book.equity[d] / cfg.start_cash * 100) for d in sorted(book.equity)]
    }
    for name, bs in bench.items():
        if bs is not None:
            series[name] = [(d, bs.equity[d] / cfg.start_cash * 100) for d in sorted(bs.equity)]
    held, _ = pack_cmd._holdings(conn, settings, cfg, days[-1], now)
    entered = [x for x in lists if x.list_date < days[-1]]
    buys, sells = _changes(lists)
    return BookView(
        book_id=book_id,
        start=plan[0].session,
        last=days[-1],
        n_lists=len(lists),
        book=_stat(book_id, book, cfg.start_cash),
        benchmarks=tuple(_stat(n, s, cfg.start_cash) for n, s in bench.items()),
        beta=b,
        turnover=sum(book.turnover) / len(book.turnover) if book.turnover else None,
        beats=beats,
        draws=len(finals),
        chart=series,
        holdings=_holding_rows(held, entered, cfg.profile.max_hold_sessions),
        buys=buys,
        sells=sells,
        latest_list=lists[-1].list_date,
        sources=source_ages(conn, now),
    )


def build_desk(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    now: datetime,
    books: Sequence[str] | None = None,
) -> list[BookView]:
    """The view of every book with stored lists (or only `books`), oldest id first.
    Empty when no list is stored yet; a book with no stored close yet is left out."""
    base = PicksConfig()
    found = discover_books(picks_dir(settings, base), base.book_id)
    out: list[BookView] = []
    for book_id, directory in sorted(found.items()):
        if books is not None and book_id not in books:
            continue
        lists = record.stored_lists(directory)
        if not lists:
            continue
        cfg = _book_cfg(base, book_id)
        if cfg is None or picks_dir(settings, cfg) != directory:
            continue
        view = _view(conn, settings, cfg, book_id, lists, now)
        if view is not None:
            out.append(view)
    return out


def pending_books(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    directory: Path,
    default_id: str,
    scored: Sequence[str],
    now: datetime,
    books: Sequence[str] | None = None,
) -> list[tuple[str, date]]:
    """(book id, its last list date) for each book found in `directory`, left out of
    `scored`, whose lists hold no stored close since entry yet; restricted to `books` when
    given, and skipping any folder that is not a book. Sorted by book id."""
    pending: list[tuple[str, date]] = []
    for book_id, path in sorted(discover_books(directory, default_id).items()):
        if (books is not None and book_id not in books) or book_id in scored:
            continue
        cfg = _book_cfg(PicksConfig(), book_id)
        if cfg is None or picks_dir(settings, cfg) != path:
            continue
        lists = record.stored_lists(path)
        if lists and not _closes_since_entry(conn, cfg, lists, now):
            pending.append((book_id, lists[-1].list_date))
    return pending


def _closes_since_entry(
    conn: duckdb.DuckDBPyConnection,
    cfg: PicksConfig,
    lists: Sequence[PickList],
    now: datetime,
) -> bool:
    """Whether the store holds a close on or after the session the first list is entered,
    as known at `now` (for the book's pick names and its benchmarks)."""
    entry = next_session(lists[0].list_date)
    names = sorted({p.ticker for x in lists for p in x.picks} | set(cfg.benchmarks))
    market = load_series(conn, names, entry, now)
    return any(day >= entry for bars in market.closes.values() for day in bars)


def _book_cfg(base: PicksConfig, book_id: str) -> PicksConfig | None:
    """The config selected to the book whose records folder `book_id` names: the default
    book's own folder (its account token) or a configured book's subfolder. None for any
    other folder, which is not a book and is not scored."""
    for name, prof in base.books.items():
        if book_id in (prof.account, prof.subdir):
            return base.select(name)
    return None


def pct(value: float | None, signed: bool = True) -> str:
    """A fraction as a percent, or n/a."""
    if value is None:
        return "n/a"
    return f"{value:+.1%}" if signed else f"{value:.1%}"


def lead_points(view: BookView) -> float | None:
    """Book return minus the first benchmark's, in percentage points."""
    if not view.benchmarks or view.book.ret is None or view.benchmarks[0].ret is None:
        return None
    return (view.book.ret - view.benchmarks[0].ret) * 100


def sentence(view: BookView) -> str:
    """One plain sentence: "daily: +1.2% vs SPY +0.8% since 2026-12-07, 3 lists, beats 61 of
    100 random lists"."""
    bench = view.benchmarks[0] if view.benchmarks else None
    vs = f" vs {bench.name} {pct(bench.ret)}" if bench else ""
    control = f", beats {view.beats} of {view.draws} random lists" if view.beats is not None else ""
    lists = f"{view.n_lists} list{'' if view.n_lists == 1 else 's'}"
    return f"{view.book_id}: {pct(view.book.ret)}{vs} since {view.start}, {lists}{control}"


def headline(view: BookView) -> list[tuple[str, str]]:
    """The headline row as (label, text) pairs."""
    lead = lead_points(view)
    rows = [("Return", pct(view.book.ret))]
    for b in view.benchmarks:
        rows.append((b.name, pct(b.ret)))
    rows.append(("Lead", "n/a" if lead is None else f"{lead:+.1f} pts"))
    rows.append(("Drawdown", pct(view.book.drawdown, signed=False)))
    for b in view.benchmarks:
        rows.append((f"{b.name} drawdown", pct(b.drawdown, signed=False)))
    rows.append(("Beta", "n/a" if view.beta is None else f"{view.beta:.2f}"))
    rows.append(("Turnover", pct(view.turnover, signed=False)))
    rows.append(
        (
            "Random lists",
            "n/a" if view.beats is None else f"beats {view.beats} of {view.draws}",
        )
    )
    rows.append(("Lists", str(view.n_lists)))
    return rows


def summary_lines(views: Sequence[BookView], pending: Sequence[tuple[str, date]] = ()) -> list[str]:
    """The text `picks summary` prints: per book the sentence, then the headline numbers,
    then one block per `pending` book (book id and list date); "No pick lists yet." when
    neither is found."""
    out: list[str] = []
    for v in views:
        out.append(sentence(v))
        out.append("  " + "; ".join(f"{k} {t}" for k, t in headline(v)))
    out.extend(states(pending))
    return out or ["No pick lists yet."]


def states(pending: Sequence[tuple[str, date]] = ()) -> list[str]:
    """One block per book found but not scored: its list started and no close since entry
    yet (`pending`, as book id and list date)."""
    return [f"Book {book}: list {day} started; no close since entry yet" for book, day in pending]


def age_text(source: SourceAge) -> str:
    """ "prices_daily: 2026-12-04 21:30 UTC (1.2 days old)"."""
    if source.latest is None or source.age_days is None:
        return f"{source.source}: nothing stored"
    stamp = source.latest.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return f"{source.source}: {stamp} ({source.age_days:.1f} days old)"
