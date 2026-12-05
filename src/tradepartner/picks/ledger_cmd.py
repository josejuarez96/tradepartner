"""`tradepartner picks predict|resolve|ledger-report`: the store edge of the prediction ledger.
Rules, rows and statistics live in `ledger.py`."""

from __future__ import annotations

import hashlib
import random
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import polars as pl

from tradepartner.backtest.delisting_value import (
    delisting_exit_factor,
    delisting_exit_valuation,
    ended_listings,
    merger_exit_frame,
)
from tradepartner.calendar import is_session, next_session, session_close, session_open
from tradepartner.config import Settings
from tradepartner.config_backtest import DELISTING_POLICIES
from tradepartner.execution.lock import LockHeld, run_lock
from tradepartner.picks import journal, journal_exec, journal_risk
from tradepartner.picks import ledger as lg
from tradepartner.picks.commands import (
    StoreBusy,
    eligible_rows,
    load_series,
    picks_dir,
    read_store,
    resolve_ids,
    stated_exits,
)
from tradepartner.picks.record import RecordError
from tradepartner.picks.rules import LedgerRefused, PickList, PicksConfig, Refused, aged_out
from tradepartner.picks.score import (
    Forecast,
    ForecastScores,
    Market,
    Rebalance,
    score_forecasts,
    simulate,
)
from tradepartner.store.asof import (
    ForkedChainError,
    adjusted_prices_as_of,
    prices_as_of,
    refuse_forked_chains,
)
from tradepartner.store.delisting_reasons import delisting_reasons_as_of
from tradepartner.store.delistings import listing_ends_as_of


def sectors_of(
    conn: duckdb.DuckDBPyConnection, security_ids: Sequence[str], at: datetime
) -> dict[str, str]:
    """security id -> SIC major group from the latest classification known by `at`
    (absent where the store holds no SIC code)."""
    if not security_ids:
        return {}
    rows = conn.execute(
        "SELECT security_id, sic FROM classifications WHERE security_id IN (SELECT unnest(?)) "
        "AND known_at <= ? AND sic IS NOT NULL QUALIFY row_number() OVER "
        "(PARTITION BY security_id ORDER BY known_at DESC) = 1",
        [list(security_ids), at],
    ).fetchall()
    return {sid: f"{int(sic):04d}"[:2] for sid, sic in rows}


def sector_pool(
    conn: duckdb.DuckDBPyConnection, asof: date, known_at: datetime, cfg: PicksConfig
) -> dict[str, list[tuple[str, str]]]:
    """Sector -> sorted (ticker, security id) of the eligible names on `asof`, as known
    at `known_at` (the universe as it was, never rebuilt from later facts)."""
    rows = eligible_rows(conn, asof, known_at, cfg)
    sec = sectors_of(conn, [r[0] for r in rows], known_at)
    out: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for sid, ticker, _, _ in rows:
        if sid in sec:
            out[sec[sid]].append((ticker, sid))
    return {k: sorted(v) for k, v in out.items()}


def build_rows(
    conn: duckdb.DuckDBPyConnection,
    picks: PickList,
    *,
    book: str,
    cfg: PicksConfig,
    lcfg: lg.LedgerConfig,
    known_at: datetime,
    run_id: str,
    orders: dict[str, list[str]] | None,
    aged: frozenset[str] = frozenset(),
    require_orders: bool = False,
) -> tuple[list[lg.Prediction], list[str]]:
    """The predictions a pick file states, plus the lines refusing it. `orders` (ticker ->
    client order ids) means the file is being traded: a nonzero pick is `traded`, a missing
    horizon or comparison takes the book profile's default; with None (`picks predict`) both must be
    stated, per row or as a file-level line. A pick in `aged` is only closed by the hold limit,
    so it is not a traded keep. With `require_orders` a pick is `traded` only when `orders`
    holds an order id for it (a backfill, which cannot know a held keep)."""
    problems: list[str] = []
    out: list[lg.Prediction] = []
    pick_names = {p.ticker for p in picks.picks}
    for t in sorted(set(picks.cuts) & pick_names):
        problems.append(f"{t}: both a pick and a skeptic cut")
    asof = picks.list_date
    pools = sector_pool(conn, asof, known_at, cfg) if is_session(asof) else {}
    batch = pick_names | set(picks.candidates) | set(picks.cuts)
    candidate_names: set[str] = set()
    if not lg.valid_data_use(picks.data_use):
        problems.append("data_use must be own or research_only:<vendor>")
    if picks.archive_sha256 and not re.fullmatch(r"[0-9a-f]{64}", picks.archive_sha256):
        problems.append("archive_sha256 must be a SHA-256 hex digest")

    def one(
        ticker: str, source: str, direction: str, weight: float, row: object, reason: str
    ) -> None:
        horizon = getattr(row, "horizon", None)
        if horizon is None:
            # the pick's own stated hold (B13, #3941), within what the ledger can score
            # it is sold at the open after N completed sessions past entry, so it is held
            # through N + 1 closes counting the entry session, as `lg.exit_session` counts
            stated = journal_exec.hold_days(reason)
            if stated is not None and stated + 1 <= lcfg.max_horizon_sessions:
                horizon = stated + 1
        horizon = picks.horizon if horizon is None else horizon
        comparison = getattr(row, "comparison", None) or picks.comparison
        if orders is not None:
            horizon = cfg.profile.prediction_horizon_sessions if horizon is None else horizon
            comparison = comparison or cfg.profile.prediction_comparison
        if horizon is None:
            problems.append(f"{ticker}: no horizon (a `horizon` column or a `horizon:` line)")
        if not comparison:
            problems.append(f"{ticker}: no comparison (a `comparison` column or line)")
        ids = resolve_ids(conn, ticker, asof, known_at)
        if not ids:
            problems.append(f"{ticker}: unknown ticker on {asof}")
            return
        if horizon is None or not comparison:
            return
        if comparison == "sector" and ids[0] not in sectors_of(conn, ids[:1], known_at):
            problems.append(f"{ticker}: comparison sector, but the store has no sector for it")
            return
        traded = orders is not None and weight != 0 and ticker not in aged
        if require_orders and not (orders or {}).get(ticker):
            traded = False
        out.append(
            lg.Prediction(
                run_id=run_id,
                book=book,
                asof=asof,
                known_at=known_at.astimezone(UTC),
                security_id=ids[0],
                ticker=ticker,
                source=source,
                screen=picks.screen,
                screen_version=picks.screen_version,
                direction=direction,
                horizon=horizon,
                comparison=comparison,
                probability=getattr(row, "probability", None),
                reason=reason,
                sell_condition=getattr(row, "sell_condition", "") or journal_exec.sell_text(reason),
                model=picks.model,
                prompt_version=picks.prompt_version,
                traded=traded,
                order_ids=tuple((orders or {}).get(ticker, ())) if traded else (),
                data_use=picks.data_use,
                archive_sha256=picks.archive_sha256,
            )
        )

    for pk in picks.picks:
        direction = pk.direction or ("short" if pk.weight < 0 else "long")
        # the control book's list is a screen's, written by no analyst
        source = pk.source or ("mechanical" if cfg.profile.list_source == "screen" else "analyst")
        if source == "candidate":
            if pk.ticker in candidate_names:
                problems.append(f"{pk.ticker}: duplicate candidate")
            candidate_names.add(pk.ticker)
            if pk.weight != 0 or pk.probability is not None:
                problems.append(f"{pk.ticker}: a candidate needs zero weight and no probability")
            if not is_session(asof):
                problems.append(f"{pk.ticker}: {asof} is not a trading session")
            if not resolve_ids(conn, pk.ticker, asof, known_at):
                problems.append(f"{pk.ticker}: unknown ticker on {asof}")
            continue
        if source in ("analyst_pass", "skeptic_cut") and pk.weight != 0:
            problems.append(f"{pk.ticker}: an untraded forecast needs zero weight")
            continue
        if source in ("analyst_pass", "skeptic_cut") and pk.probability is None:
            problems.append(f"{pk.ticker}: an untraded forecast needs a stated probability")
            continue
        if source not in ("analyst", "human", "mechanical", "analyst_pass", "skeptic_cut"):
            problems.append(f"{pk.ticker}: a pick row cannot be source {lg.inert(source, 20)}")
            continue
        if pk.weight != 0 and direction != ("short" if pk.weight < 0 else "long"):
            problems.append(f"{pk.ticker}: direction disagrees with the sign of the weight")
            continue
        one(pk.ticker, source, direction, pk.weight, pk, pk.reason)
    for t in picks.cuts:
        if t not in pick_names:
            one(t, "skeptic_cut", "long", 0.0, None, "cut by the skeptic")
    for t in picks.candidates:
        if t not in pick_names and t not in picks.cuts:
            one(t, "screen", "long", 0.0, None, "listed by the screen, not picked")
    for p in [x for x in out if x.source == "analyst"]:
        if lcfg.control_n == 0:
            break
        sec = sectors_of(conn, [p.security_id], known_at).get(p.security_id)
        peers = pools.get(sec or "", [])
        names = lg.draw_control(
            p.id, [t for t, _ in peers], lcfg.control_n, lcfg.control_seed, batch
        )
        sid_of = dict(peers)
        for t in names:
            out.append(
                replace(
                    p,
                    security_id=sid_of[t],
                    ticker=t,
                    source="random_control",
                    probability=None,
                    reason=f"random same-sector control for {p.id}",
                    sell_condition="",
                    traded=False,
                    order_ids=(),
                    control_for=p.id,
                )
            )
    return out, problems


def _append_rows(
    directory: Path,
    rows: list[lg.Prediction],
    lcfg: lg.LedgerConfig,
    now: datetime,
    *,
    skip_existing: bool,
    write: bool = True,
    require_probability: bool = True,
    appended: list[lg.Prediction] | None = None,
) -> list[str]:
    """Check and append `rows`; all or none. Returns the refusal lines (nothing written).
    The rows actually appended (after a rerun's already-stored ones are skipped) are added
    to `appended` when given."""
    path = directory / lg.PREDICTIONS
    try:
        stored = {p.id: p for p in lg.predictions(directory)}
    except RecordError as err:
        raise Refused(f"refused: {err}") from None
    if skip_existing:
        # a recorded parent keeps its stored controls: a rerun never draws new ones
        rows = [r for r in rows if r.id not in stored and (r.control_for or "") not in stored]
    have, problems = set(stored), []
    for r in rows:
        problems += lg.check(
            r, lcfg, have=have, now=now, known_ids=stored, require_probability=require_probability
        )
        have.add(r.id)
    if not problems and write:
        try:
            lg.append_chain(path, [r.body() for r in rows])
        except RecordError as err:
            raise Refused(f"refused: {err}") from None
        if appended is not None:
            appended.extend(rows)
    return problems


def uses_ledger_fields(picks: PickList) -> bool:
    """True when a pick file states anything the ledger added to the format."""
    return bool(
        picks.screen
        or picks.candidates
        or picks.cuts
        or picks.horizon is not None
        or picks.comparison
        or any(
            (p.horizon, p.comparison, p.probability, p.sell_condition, p.source, p.direction)
            != (None, None, None, "", "", "")
            for p in picks.picks
        )
    )


def run_id_of(file_text: str) -> str:
    """A short id for one pick file's contents."""
    return hashlib.sha256(file_text.encode()).hexdigest()[:12]


def _locked(s: Settings, cfg: PicksConfig, fn: Callable[[], None]) -> None:
    try:
        with run_lock(s, cfg.book_id):
            fn()
    except LockHeld as err:
        raise Refused(f"refused: {err}") from None


def _predict_file(
    file: Path,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str,
) -> None:
    """Validate a pick file as predictions and append them to the book's ledger."""
    from tradepartner.picks.rules import parse_pick_file

    s, now = settings(), clock()
    cfg, lcfg = PicksConfig().select(book), lg.LedgerConfig()
    try:
        text = file.read_text(encoding="utf-8")
        picks = parse_pick_file(text)
    except (OSError, ValueError) as err:
        raise Refused(f"bad pick file: {err}") from None
    if not Path(s.store.path).exists():
        raise Refused(f"no store at {s.store.path}")
    with duckdb.connect(s.store.path, read_only=True) as conn:
        rows, problems = build_rows(
            conn, picks, book=book, cfg=cfg, lcfg=lcfg, known_at=now,
            run_id=picks.run_id or run_id_of(text), orders=None,
        )  # fmt: skip
    directory = picks_dir(s, cfg)
    if any(pk.source == "candidate" for pk in picks.picks) and now >= session_open(
        next_session(picks.list_date)
    ):
        problems.append("candidate recorded after the next session open")
    if not problems:
        # Explicit untraded forecasts are idempotent for a rerun of the same desk record.
        untraded = all(
            p.source in ("analyst_pass", "skeptic_cut", "candidate") for p in picks.picks
        )
        # Verify the other chain before writing any predictions.
        if any(p.source == "candidate" for p in picks.picks):
            try:
                lg.candidates(directory)
            except RecordError as err:
                problems.append(str(err))
        if not problems:
            appended: list[lg.Prediction] = []
            problems = _append_rows(
                directory, rows, lcfg, now, skip_existing=untraded, appended=appended
            )
    if problems:
        raise Refused(*[f"refused: {p}" for p in problems])
    candidate_rows: list[dict[str, object]] = []
    for pk in picks.picks:
        if pk.source == "candidate":
            candidate_rows.append(
                {
                    "run_id": picks.run_id or run_id_of(text),
                    "book": book,
                    "asof": picks.list_date.isoformat(),
                    "known_at": now.astimezone(UTC).isoformat(),
                    "ticker": pk.ticker,
                    "reason": pk.reason,
                    "data_use": picks.data_use,
                    "archive_sha256": picks.archive_sha256,
                }
            )
    if candidate_rows:
        existing = lg.candidates(directory)
        keys = {(r["book"], r["asof"], r["ticker"]) for r in existing}
        lg.append_chain(
            directory / lg.CANDIDATES,
            [r for r in candidate_rows if (r["book"], r["asof"], r["ticker"]) not in keys],
        )
    by_source: dict[str, int] = defaultdict(int)
    for r in appended:
        by_source[r.source] += 1
    skipped = (
        "" if len(appended) == len(rows) else f" ({len(rows) - len(appended)} already recorded)"
    )
    out(
        f"recorded {len(appended)} predictions for {picks.list_date}: "
        f"{dict(sorted(by_source.items()))}{skipped}"
    )


def predict_backfill(
    s: Settings,
    cfg: PicksConfig,
    now: datetime,
    out: Callable[[str], None],
) -> None:
    """Backfill the ledger from the lists already stored (#3842). Each list is recorded as
    `picks run` would have: known at the list's own store time (so before its entry session's
    open, never later), the book profile's horizon and comparison, traded unless the hold
    limit closed the name. Rows already in the ledger are skipped, so a rerun adds nothing."""
    from tradepartner.picks.record import stored_lists

    lcfg = lg.LedgerConfig()
    directory = picks_dir(s, cfg)
    lists = stored_lists(directory)
    if not lists:
        raise Refused("no stored lists for this book")
    if not Path(s.store.path).exists():
        raise Refused(f"no store at {s.store.path}")
    from tradepartner.calendar import session_open
    from tradepartner.picks.reconcile import sent_orders

    sent = sent_orders(directory, cfg.book)
    problems: list[str] = []
    total = 0
    for i, lst in enumerate(lists):
        at = lst.known_at
        if at is None:
            problems.append(f"{lst.list_date}: the stored list has no known_at")
            continue
        try:
            aged = frozenset(
                aged_out(lists[:i], lst, next_session(lst.list_date), cfg.profile.max_hold_sessions)
            )
        except ValueError as err:
            problems.append(f"{lst.list_date}: {err}")
            continue
        # the orders the run logged between storing the list and the entry session's open
        opens = session_open(next_session(lst.list_date))
        orders: dict[str, list[str]] = {}
        for o in sent:
            if at <= o.at < opens:
                orders.setdefault(o.symbol, []).append(o.client_order_id)
        with duckdb.connect(s.store.path, read_only=True) as conn:
            # what that run closed on the picks' own terms, as known then (#3941)
            known = [x for x in lists[: i + 1] if x.known_at is None or x.known_at <= at]
            aged |= frozenset(stated_exits(conn, known, lst.list_date, at))
            rows, bad = build_rows(
                conn, lst, book=cfg.book, cfg=cfg, lcfg=lcfg, known_at=at,
                run_id=f"stored-{cfg.book}-{lst.list_date}", orders=orders, aged=aged,
                require_orders=True,
            )  # fmt: skip
        if not bad:
            # a list already recorded under other terms (its own horizon, or an older default)
            # has a different id: match on the pick (date and ticker, whatever its source: the
            # control book's old rows are `analyst`), never record a list twice. A stored
            # random control is not a pick and never blocks one.
            have = {
                (p.asof, p.ticker)
                for p in lg.predictions(directory)
                if p.source != "random_control"
            }
            dropped = {
                r.id for r in rows if r.source != "random_control" and (r.asof, r.ticker) in have
            }
            rows = [r for r in rows if r.id not in dropped and r.control_for not in dropped]
            bad = _append_rows(
                directory, rows, lcfg, at, skip_existing=True, require_probability=False
            )
        problems += [f"{lst.list_date}: {b}" for b in bad]
        total += 0 if bad else len(rows)
    out(f"checked {len(lists)} stored lists; {total} predictions offered, stored ones skipped")
    if problems:
        raise Refused(*[f"refused: {p}" for p in problems])


def record_run(
    s: Settings,
    cfg: PicksConfig,
    picks: PickList,
    text: str,
    now: datetime,
    orders: dict[str, list[str]],
    *,
    write: bool,
    out: Callable[[str], None],
    aged: frozenset[str] = frozenset(),
) -> None:
    """`picks run`: record each traded pick (and any screen candidates and skeptic cuts the
    file carries) as predictions. Rows already stored are skipped, so a rerun adds nothing.
    With `write` False only the count is printed (dry run)."""
    lcfg = lg.LedgerConfig()
    try:
        with read_store(s) as conn:
            rows, problems = build_rows(
                conn, picks, book=cfg.book, cfg=cfg, lcfg=lcfg, known_at=now,
                run_id=picks.run_id or run_id_of(text), orders=orders, aged=aged,
            )  # fmt: skip
    except StoreBusy as err:
        if not write:
            raise  # before the list is stored: refused, no switch
        raise Refused(*err.lines) from None  # after it: a failed run, as before
    if not problems:
        problems = _append_rows(
            picks_dir(s, cfg),
            rows,
            lcfg,
            now,
            skip_existing=True,
            write=write,
            # an old plain pick file has no probabilities; one using ledger fields must
            require_probability=uses_ledger_fields(picks),
        )
    if problems:
        lines = [f"refused: {p}" for p in problems]
        # the check before the list is stored is a plain refusal (nothing sent, no switch)
        raise (Refused if write else LedgerRefused)(*lines)
    out(f"  ledger: {'recorded' if write else 'would record'} {len(rows)} predictions")


# ---- resolve -----------------------------------------------------------------------------


def _sessions(entry: date, exit_: date) -> list[date]:
    days, d = [entry], entry
    while d < exit_:
        d = next_session(d)
        days.append(d)
    return days


def window_return(
    market: Market, ticker: str, days: Sequence[date], cost_bp: float
) -> tuple[float | None, str]:
    """Return of holding `ticker` from the open of `days[0]` to the close of `days[-1]` on the
    scorer's basis (`score.simulate`: split-adjusted shares, dividends on the ex-date, the
    cost haircut on the entry, a delisting closed out at its date), reading only `days`.
    (None, reason) when the data cannot support it."""
    closes = market.closes.get(ticker, {})
    if days[0] not in market.opens.get(ticker, {}):
        return None, f"{ticker}: no open on the entry session {days[0]}"
    gone = market.delisted.get(ticker)
    for d in days:
        if d not in closes and not (gone and d >= gone[0]):
            return None, f"{ticker}: no close on {d}"
    run = simulate([Rebalance(days[0], {ticker: 1.0})], market, list(days), 1.0, cost_bp)
    return run.equity[days[-1]] - 1.0, ""


def _note_paths(
    directory: Path,
    book: str,
    rows: Sequence[dict[str, object]],
    due: Sequence[lg.Prediction],
    markets: dict[date, Market],
    now: datetime,
) -> None:
    """The management journal's trade path for each prediction just resolved (#3870): worst
    and best close against the entry open, their sessions, and realized volatility, from the
    bars `_resolve_book` already loaded (known by `now`). Never raises: records only."""
    by_id = {p.id: p for p in due}
    for row in rows:
        try:
            if row["status"] != "resolved":
                continue
            p = by_id[str(row["prediction_id"])]
            market = markets[p.asof]
            days = _sessions(
                date.fromisoformat(str(row["entry_session"])),
                date.fromisoformat(str(row["exit_session"])),
            )
            entry = market.opens.get(p.ticker, {}).get(days[0])
            path = journal_risk.trade_path(
                entry or 0.0,
                days,
                market.closes.get(p.ticker, {}),
                market.splits.get(p.ticker),
                p.direction,
            )
            if path is None:
                continue
            journal.note_record(
                directory,
                journal_risk.PATH,
                book,
                now,
                f"path:{book}:{p.id}",
                {
                    "prediction_id": p.id,
                    "ticker": p.ticker,
                    "source": p.source,
                    "traded": p.traded,
                    "direction": p.direction,
                    "asof": p.asof.isoformat(),
                    "entry_session": days[0].isoformat(),
                    "exit_session": days[-1].isoformat(),
                    **journal_risk.path_body(path),
                },
            )
        except Exception:  # records only
            continue


def _resolve_book(
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str,
) -> None:
    """Append a resolution row for every prediction whose horizon has ended."""
    s, now = settings(), clock()
    cfg, lcfg = PicksConfig().select(book), lg.LedgerConfig()
    directory = picks_dir(s, cfg)
    preds = lg.predictions(directory)
    last = lg.latest_resolution(lg.resolutions(directory))
    replaced = {p.corrects for p in preds if p.corrects}
    due = [
        p
        for p in preds
        if p.id not in replaced
        and last.get(p.id, {}).get("status") != "resolved"
        and session_close(lg.exit_session(p.asof, p.horizon)[1]) <= now
    ]
    if not due:
        out("nothing due")
        return
    cost_bp = cfg.book_cost_bp
    peers_cache: dict[tuple[date, datetime], dict[str, list[tuple[str, str]]]] = {}
    with duckdb.connect(s.store.path, read_only=True) as conn:
        members: dict[str, list[str]] = {}
        for p in due:
            if p.comparison == "SPY":
                members[p.id] = ["SPY"]
            elif p.comparison == "same_screen":
                names = {
                    q.ticker
                    for q in preds
                    if (q.screen, q.screen_version, q.asof) == (p.screen, p.screen_version, p.asof)
                    and q.source != "random_control"
                    and q.id not in replaced
                    and q.ticker != p.ticker
                }
                members[p.id] = sorted(names)
            else:
                key = (p.asof, p.known_at)
                if key not in peers_cache:
                    peers_cache[key] = sector_pool(conn, p.asof, p.known_at, cfg)
                sec = sectors_of(conn, [p.security_id], p.known_at).get(p.security_id, "")
                pool = sorted({t for t, _ in peers_cache[key].get(sec, [])} - {p.ticker})
                rng = random.Random(f"{lcfg.control_seed}|{p.id}")
                members[p.id] = sorted(rng.sample(pool, min(len(pool), lcfg.sector_peers_max)))
        markets: dict[date, Market] = {}
        for asof in sorted({p.asof for p in due}):
            group = [p for p in due if p.asof == asof]
            wanted = sorted({p.ticker for p in group} | {t for p in group for t in members[p.id]})
            since = min(lg.exit_session(p.asof, p.horizon)[0] for p in group)
            # every name is resolved on the prediction's own asof, so a reused or renamed
            # ticker is the issuer it was then
            markets[asof] = load_series(
                conn, wanted, since, now, resolve_on=dict.fromkeys(wanted, asof)
            )
        mismatch = {
            p.id for p in due if resolve_ids(conn, p.ticker, p.asof, now)[:1] != [p.security_id]
        }
    rows: list[dict[str, object]] = []
    for p in due:
        entry, exit_ = lg.exit_session(p.asof, p.horizon)
        days = _sessions(entry, exit_)
        body: dict[str, object] = {
            "prediction_id": p.id,
            "book": book,
            "known_at": now.astimezone(UTC).isoformat(),
            "entry_session": entry.isoformat(),
            "exit_session": exit_.isoformat(),
            "status": "unresolvable",
            "reason": "",
            "ret": None,
            "comparison_ret": None,
            "comparison_n": 0,
            "excess": None,
        }
        market = markets[p.asof]
        ret, why = window_return(market, p.ticker, days, cost_bp)
        if p.id in mismatch:
            ret, why = None, f"{p.ticker} no longer maps to the stored security {p.security_id}"
        crets = [
            r
            for t in members[p.id]
            if (r := window_return(market, t, days, cost_bp)[0]) is not None
        ]
        if ret is None:
            body["reason"] = why
        elif not crets:
            body["reason"] = f"no comparison data ({p.comparison}, {len(members[p.id])} names)"
        elif len(crets) < len(members[p.id]):
            body["reason"] = (
                f"incomplete comparison ({p.comparison}): {len(crets)} of "
                f"{len(members[p.id])} names have data"
            )
        else:
            cret = sum(crets) / len(crets)
            sign = -1.0 if p.direction == "short" else 1.0
            body.update(
                status="resolved", ret=ret, comparison_ret=cret, comparison_n=len(crets),
                excess=sign * (ret - cret),
            )  # fmt: skip
        before = last.get(p.id)
        if before is None or any(before.get(k) != body[k] for k in ("status", "reason", "excess")):
            rows.append(body)
    if rows:
        lg.append_chain(directory / lg.RESOLUTIONS, rows)
        _note_paths(directory, book, rows, due, markets, now)
    done = sum(r["status"] == "resolved" for r in rows)
    out(
        f"{len(due)} due: {done} resolved, {len(rows) - done} unresolvable, "
        f"{len(due) - len(rows)} unchanged"
    )


# ---- report ------------------------------------------------------------------------------


def _report_book(
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str,
) -> None:
    """Print the ledger's numbers by source and by screen, and the two paired comparisons.
    Numbers only: no verdict is printed."""
    s, now = settings(), clock()
    cfg, lcfg = PicksConfig().select(book), lg.LedgerConfig()
    directory = picks_dir(s, cfg)
    preds = lg.predictions(directory)
    if not preds:
        raise Refused("no predictions yet")
    last = lg.latest_resolution(lg.resolutions(directory))
    replaced = {p.corrects for p in preds if p.corrects}
    live = [p for p in preds if p.id not in replaced]
    scored: list[lg.Scored] = []
    unresolvable = 0
    unres_by: dict[str, int] = defaultdict(int)
    for p in live:
        row = last.get(p.id)
        if row is None:
            continue
        if row["status"] == "resolved":
            scored.append(lg.Scored(p, float(str(row["excess"]))))
        else:
            unresolvable += 1
            unres_by[p.source] += 1
    pending = len(live) - len(scored) - unresolvable
    out(
        f"ledger {book} as of {now.date()}: {len(live)} predictions, {len(scored)} resolved, "
        f"{unresolvable} unresolvable, {pending} unresolved (horizon open or not yet run)"
    )
    out("excess = direction-adjusted return minus the comparison's return over the same sessions")
    out(
        "se rule: rows are one cluster when their entry dates fall in the same block one horizon "
        "wide, or they name the same ticker with entry dates less than a block apart (any source, "
        "any horizon); dates = clusters. paired differences cluster their dates in the same blocks"
    )
    out("by source")
    for src in lg.SOURCES:
        rows = [r for r in scored if r.pred.source == src]
        if rows or unres_by.get(src):
            out("  " + lg.stat_line(src, lg.stat(rows)) + f" unresolvable={unres_by.get(src, 0)}")
    out("by screen (random controls excluded)")
    screens = sorted({r.pred.screen for r in scored if r.pred.source != "random_control"})
    for name in screens:
        rows = [r for r in scored if r.pred.screen == name and r.pred.source != "random_control"]
        out("  " + lg.stat_line(lg.inert(name, 24) if name else "(none)", lg.stat(rows)))
    analyst = [r for r in scored if r.pred.source == "analyst"]
    passes = [r for r in scored if r.pred.source == "analyst_pass"]
    unpicked = [r for r in scored if r.pred.source == "screen"]
    keeps = [r for r in analyst if r.pred.traded]
    cuts = [r for r in scored if r.pred.source == "skeptic_cut"]

    def paired(label: str, a: list[lg.Scored], b: list[lg.Scored], na: str, nb: str) -> None:
        diff, se, dates, ra, rb = lg.paired_difference(a, b)
        out(
            f"{label}: difference in mean excess {lg._f(diff, '+.4f')}, se {lg._f(se, '.4f')}, "
            f"over {dates} entry dates ({na} n={ra}, {nb} n={rb}; same screen and date only)"
        )

    out("paired comparisons")
    paired(
        "  analyst picks minus unpicked screen candidates", analyst, unpicked, "analyst", "unpicked"
    )
    paired("  analyst picks minus reviewed passes", analyst, passes, "analyst", "passes")
    paired("  traded keeps minus skeptic cuts", keeps, cuts, "keeps", "cuts")
    pct, covered = lg.control_percentile(
        analyst,
        [r for r in scored if r.pred.source == "random_control"],
        {p.corrects: p.id for p in preds if p.corrects},
    )
    out(f"  analyst mean percentile among its random controls: {lg._f(pct, '.3f')} (n={covered})")
    if lcfg.sample_rows and analyst:
        out("sample of resolved analyst predictions (free text shown as quoted data)")
        for r in sorted(analyst, key=lambda x: (x.pred.asof, x.pred.ticker))[: lcfg.sample_rows]:
            p = r.pred
            out(
                f"  {p.asof} {p.ticker} {p.direction} h={p.horizon} vs {p.comparison} "
                f"excess={r.excess:+.4f} reason={lg.inert(p.reason, lcfg.reason_chars)}"
            )


def _correct(
    file: Path,
    pid: str,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str,
) -> None:
    from tradepartner.picks.rules import parse_pick_file

    s, now = settings(), clock()
    cfg, lcfg = PicksConfig().select(book), lg.LedgerConfig()
    directory = picks_dir(s, cfg)
    stored = {p.id: p for p in lg.predictions(directory)}
    old = stored.get(pid)
    if old is None:
        raise Refused(f"refused: no stored prediction {lg.inert(pid, 20)}")
    if any(p.corrects == pid for p in stored.values()):
        raise Refused("refused: that prediction is already corrected; correct the latest row")
    try:
        text = file.read_text(encoding="utf-8")
        picks = parse_pick_file(text)
    except (OSError, ValueError) as err:
        raise Refused(f"bad pick file: {err}") from None
    if picks.candidates or picks.cuts or len(picks.picks) != 1:
        raise Refused("refused: a correction file holds exactly one pick row and no candidates")
    if picks.list_date != old.asof or picks.picks[0].ticker != old.ticker:
        raise Refused("refused: a correction keeps the old row's date and ticker")
    with duckdb.connect(s.store.path, read_only=True) as conn:
        rows, problems = build_rows(
            conn, picks, book=book, cfg=cfg, lcfg=lcfg, known_at=now,
            run_id=run_id_of(text), orders=None,
        )  # fmt: skip
    new = [
        replace(
            r,
            source=old.source,
            corrects=pid,
            traded=old.traded,
            order_ids=old.order_ids,
            control_for=old.control_for,
        )
        for r in rows
        if r.source != "random_control"
    ]
    if not problems:
        problems = _append_rows(directory, new, lcfg, now, skip_existing=False)
    if problems:
        raise Refused(*[f"refused: {p}" for p in problems])
    out(f"recorded correction {new[0].id} of {pid}; both rows stay in the chain")


def correct_prediction(
    file: Path,
    pid: str,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str,
) -> None:
    """Append a new row that supersedes prediction `pid` (holds the book's run lock)."""
    cfg = PicksConfig().select(book)
    _locked(
        settings(),
        cfg,
        lambda: _guard(
            lambda: _correct(file, pid, settings=settings, clock=clock, out=out, book=book)
        ),
    )


def _guard(fn: Callable[[], None]) -> None:
    try:
        fn()
    except RecordError as err:
        raise Refused(f"refused: {err}") from None


def predict_file(
    file: Path,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str,
) -> None:
    """Validate a pick file as predictions and append them (holds the book's run lock)."""
    cfg = PicksConfig().select(book)
    _locked(
        settings(),
        cfg,
        lambda: _guard(
            lambda: _predict_file(file, settings=settings, clock=clock, out=out, book=book)
        ),
    )


def predict_stored(
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str,
) -> None:
    """`picks predict --backfill`: backfill the ledger (holds the run lock)."""
    cfg = PicksConfig().select(book)
    s = settings()
    _locked(s, cfg, lambda: _guard(lambda: predict_backfill(s, cfg, clock(), out)))


def resolve_book(
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str,
) -> None:
    """Append resolution rows for predictions whose horizon has ended (holds the run lock)."""
    cfg = PicksConfig().select(book)
    _locked(
        settings(),
        cfg,
        lambda: _guard(lambda: _resolve_book(settings=settings, clock=clock, out=out, book=book)),
    )


def report_book(
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str,
) -> None:
    """Print the ledger's numbers (read only)."""
    _guard(lambda: _report_book(settings=settings, clock=clock, out=out, book=book))


# ---- probability scoring --------------------------------------------------------------


def _forecast_prices(
    conn: duckdb.DuckDBPyConnection,
    p: lg.Prediction,
    entry: date,
    exit_: date,
    at: datetime,
) -> dict[str, dict[date, tuple[float, float]]]:
    """Entry open and exit close, with splits and dividends known at the exit close."""
    spy_ids = resolve_ids(conn, "SPY", p.asof, p.known_at)
    if not spy_ids:
        return {}
    ids = {p.ticker: p.security_id, "SPY": spy_ids[0]}
    bars = adjusted_prices_as_of(
        conn, at, list(ids.values()), include_dividends=True, sessions_from=entry
    )
    out: dict[str, dict[date, tuple[float, float]]] = {name: {} for name in ids}
    by_id = {sid: name for name, sid in ids.items()}
    for row in bars.iter_rows(named=True):
        name = by_id.get(str(row["security_id"]))
        day = row["session"]
        if name is not None and entry <= day <= exit_:
            out[name][day] = (float(row["open"]), float(row["close"]))
    return out


def _delisted_close(
    conn: duckdb.DuckDBPyConnection,
    p: lg.Prediction,
    entry: date,
    exit_: date,
    at: datetime,
    prices: Mapping[str, Mapping[date, tuple[float, float]]],
    settings: Settings,
) -> tuple[bool, float | None]:
    """Whether the name ended inside the horizon, and its adjusted exit value if known."""
    ends = ended_listings(listing_ends_as_of(conn, at, settings, [p.security_id]), exit_)
    listing = ends.get(p.security_id)
    if listing is None:
        return False, None
    end = listing.get("end_session")
    if not isinstance(end, date) or not entry <= end < exit_:
        return False, None
    adjusted = prices.get(p.ticker, {}).get(end)
    if adjusted is None:
        return True, None
    raw = prices_as_of(conn, at, [p.security_id], sessions_from=end).filter(
        pl.col("session") == end
    )
    if raw.is_empty() or float(raw["close"][0]) <= 0:
        return True, None
    reasons = delisting_reasons_as_of(conn, at, [p.security_id]).to_dicts()
    try:
        mergers = merger_exit_frame(
            conn, at, [p.security_id], lambda t, ids: refuse_forked_chains(conn, t, ids)
        ).to_dicts()
    except ForkedChainError:
        return True, None
    # Outcome measurement uses the explore policy (`failure_v1` by default), as the explore
    # engine does; `backtest.delisting_failure_return` defaults to `none`, which would leave
    # failures unvalued while mergers resolve (a worse survivorship bias).
    policy = settings.explore.delisting_failure_return
    if policy == "none":
        return True, adjusted[1]
    try:
        valuation = delisting_exit_valuation(
            p.security_id,
            listing,
            reasons,
            mergers,
            end,
            DELISTING_POLICIES[policy],
            policy,
            defaultdict(int),
        )
    except ValueError:
        return True, None
    factor = delisting_exit_factor(valuation, float(raw["close"][0]))
    return True, adjusted[1] * factor


def resolve_forecast(
    conn: duckdb.DuckDBPyConnection,
    p: lg.Prediction,
    now: datetime,
    settings: Settings,
) -> int | None:
    """Resolve a SPY claim only when its exit close and both price windows exist."""
    outcome, _ = _forecast_result(conn, p, now, settings)
    return outcome


def _forecast_result(
    conn: duckdb.DuckDBPyConnection,
    p: lg.Prediction,
    now: datetime,
    settings: Settings,
) -> tuple[int | None, str | None]:
    """Resolve once, retaining the reason when the required data is unavailable."""
    if p.comparison != "SPY" or p.ticker == "SPY" or p.probability is None:
        return None, "unsupported" if p.comparison != "SPY" or p.ticker == "SPY" else "no_data"
    entry, exit_ = lg.exit_session(p.asof, p.horizon)
    at = session_close(exit_)
    if now < at:
        return None, "pending"
    prices = _forecast_prices(conn, p, entry, exit_, at)
    name = prices.get(p.ticker, {})
    spy = prices.get("SPY", {})
    if name.get(entry) is None or spy.get(entry) is None or spy.get(exit_) is None:
        return None, "no_data"
    if name[entry][0] <= 0 or spy[entry][0] <= 0:
        return None, "no_data"
    name_close = name.get(exit_)
    if name_close is None:
        delisted, value = _delisted_close(conn, p, entry, exit_, at, prices, settings)
        if not delisted or value is None:
            return None, "delisted_unvalued" if delisted else "no_data"
        name_return = value / name[entry][0] - 1
    else:
        name_return = name_close[1] / name[entry][0] - 1
    spy_return = spy[exit_][1] / spy[entry][0] - 1
    sign = -1 if p.direction == "short" else 1
    return int(sign * (name_return - spy_return) > 0), None


def _reason_text(reasons: Mapping[str, int] | None) -> str:
    if not reasons:
        return ""
    return " (" + " ".join(f"{k}={v}" for k, v in sorted(reasons.items())) + ")"


def _status(p: lg.Prediction) -> str:
    return (
        p.source
        if p.source in ("analyst_pass", "skeptic_cut")
        else "candidate"
        if p.source == "screen"
        else "pick"
    )


def unresolved_reason(
    p: lg.Prediction,
    now: datetime,
    conn: duckdb.DuckDBPyConnection | None = None,
    settings: Settings | None = None,
) -> str:
    """Why a forecast has no outcome: not due, not scorable, or missing (incl. delisted) data."""
    if p.comparison != "SPY" or p.ticker == "SPY":
        return "unsupported"
    if now < session_close(lg.exit_session(p.asof, p.horizon)[1]):
        return "pending"
    if conn is not None and settings is not None and p.probability is not None:
        _, reason = _forecast_result(conn, p, now, settings)
        return reason or "no_data"
    return "no_data"


def _score_line(
    label: str, scores: ForecastScores, unresolved: int, reasons: Mapping[str, int] | None = None
) -> str:
    def f(value: float | None) -> str:
        return "n/a" if value is None else f"{value:.4f}"

    return (
        f"{label}: n={scores.n} unresolved={unresolved}{_reason_text(reasons)} "
        f"brier={f(scores.brier)} log_loss={f(scores.log_loss)} "
        f"half_brier={f(scores.half_brier)} half_log_loss={f(scores.half_log_loss)} "
        f"base_brier={f(scores.base_brier)} base_log_loss={f(scores.base_log_loss)}"
    )


def score_book(
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str,
) -> None:
    """Print point-in-time probability scores from the ledger and read-only store."""
    if book not in ("fast", "slow", "all"):
        raise Refused("book must be fast, slow or all")
    s, now, lcfg = settings(), clock(), lg.LedgerConfig()
    books = ("fast", "slow") if book == "all" else (book,)
    predictions: list[lg.Prediction] = []
    for name in books:
        directory = picks_dir(s, PicksConfig().select(name))
        stored = lg.predictions(directory)
        replaced = {p.corrects for p in stored if p.corrects}
        predictions.extend(p for p in stored if p.id not in replaced and p.probability is not None)
    resolved: list[Forecast] = []
    unresolved: list[lg.Prediction] = []
    why: dict[int, str] = {}
    with read_store(s) as conn:
        for p in predictions:
            outcome, reason = _forecast_result(conn, p, now, s)
            if outcome is None:
                unresolved.append(p)
                assert reason is not None
                why[id(p)] = reason
                continue
            exit_ = lg.exit_session(p.asof, p.horizon)[1]
            category = _status(p)
            assert p.probability is not None
            resolved.append(
                Forecast(p.probability, outcome, p.known_at, session_close(exit_), p.book, category)
            )

    edges = lcfg.probability_bucket_edges
    out(f"probability scores as of {now.isoformat()} (lower is better; gross of costs)")

    def counts(group: list[lg.Prediction]) -> dict[str, int]:
        found: dict[str, int] = {}
        for p in group:
            found[why[id(p)]] = found.get(why[id(p)], 0) + 1
        return found

    all_scores = score_forecasts(resolved, edges)
    out(_score_line("all", all_scores, len(unresolved), counts(unresolved)))
    for name in books:
        subset = [r for r in resolved if r.book == name]
        out(
            _score_line(
                f"book {name}",
                score_forecasts(subset, edges, history=resolved),
                sum(p.book == name for p in unresolved),
                counts([p for p in unresolved if p.book == name]),
            )
        )
    for name in ("pick", "analyst_pass", "skeptic_cut", "candidate"):
        subset = [r for r in resolved if r.status == name]
        out(
            _score_line(
                f"status {name}",
                score_forecasts(subset, edges, history=resolved),
                sum(_status(p) == name for p in unresolved),
                counts([p for p in unresolved if _status(p) == name]),
            )
        )
    out("reliability: bucket n mean_probability observed")
    for bucket in all_scores.reliability:
        mean = "n/a" if bucket.mean_probability is None else f"{bucket.mean_probability:.4f}"
        observed = "n/a" if bucket.observed is None else f"{bucket.observed:.4f}"
        out(
            f"  [{bucket.low:.2f}, {bucket.high:.2f}{']' if bucket.high == 1 else ')'} "
            f"{bucket.n} {mean} {observed}"
        )
