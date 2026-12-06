"""`tradepartner picks pack`: read-only research pack from the point-in-time store.

Every value comes through the as-of readers (`prices_as_of` family, `securities_as_of`,
`statement_facts_as_of`, `live_actions_as_of`, `latest_shares_as_of`) or a `known_at <= t`
filter on `filing_index`, with `t` the end of the as-of day, never later than now."""

from __future__ import annotations

import csv
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from pathlib import Path

import duckdb
import polars as pl

from tradepartner.calendar import next_session, previous_session, session_close
from tradepartner.config import Settings
from tradepartner.discovery import memory, screens
from tradepartner.discovery import records as findings
from tradepartner.picks import journal, reconcile, record
from tradepartner.picks.commands import eligible_rows, picks_dir, resolve_ids
from tradepartner.picks.pack import (
    FACT_BASES,
    FACTS,
    Form4Row,
    Holding,
    PackConfig,
    ScreenRow,
    candidate_screen,
    columns,
    columns_files,
    distance_from_high,
    events_section,
    exhausted,
    filings_since,
    gap,
    holdings,
    insider_flow,
    insider_net,
    movers,
    quarter_trend,
    recent_actions,
    recent_filings,
    screen_section,
    session_return,
    sic_division,
    split_adjusted_volumes,
    staleness,
    summary,
    trailing_returns,
    volume_ratio,
)
from tradepartner.picks.rules import PicksConfig, Refused
from tradepartner.store.asof import (
    adjusted_prices_as_of,
    borrow_status_as_of,
    filing_events_as_of,
    form4_original_expr,
    live_actions_as_of,
    rates_as_of,
    sec_filing_events_as_of,
    sec_form4_newest_known_at,
    sec_form4_transactions_as_of,
    statement_facts_as_of,
)
from tradepartner.store.classify import classifications_as_of
from tradepartner.store.db import open_read_only
from tradepartner.store.delistings import delistings_as_of
from tradepartner.store.filing_index import accepted_by_forms
from tradepartner.store.master import securities_as_of
from tradepartner.store.statement_derivation import (
    ReportedFact,
    derive_statement_facts,
    latest_by_basis,
)
from tradepartner.universe import latest_shares_as_of

HISTORY_DAYS = 400


def _fail(message: str) -> Refused:
    return Refused(message)


def _t(as_of: date, now: datetime) -> datetime:
    """End of the as-of day, never past now."""
    return min(now, datetime.combine(as_of, time(23, 59, 59), tzinfo=UTC))


def _facts(rows: list[dict[str, object]]) -> list[ReportedFact]:
    return [
        ReportedFact(
            str(r["fact_name"]),
            float(r["value"]),  # type: ignore[arg-type]
            r["period_start"],  # type: ignore[arg-type]
            r["period_end"],  # type: ignore[arg-type]
            int(r["period_days"]),  # type: ignore[call-overload]
            r["known_at"],  # type: ignore[arg-type]
            str(r["xbrl_tag"]),
        )
        for r in rows
    ]


def pack_picks(
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    as_of: str | None,
    out: Path | None,
    ticker: str | None,
    echo: Callable[[str], None],
    book: str = "slow",
) -> None:
    """Write the eligible universe's stored facts as a CSV and a markdown summary (a book
    with an event section adds the day's movers, volume spikes and filings), or with
    `ticker` print one company's stored fundamentals history and filings."""
    s, cfg, now = settings(), PicksConfig().select(book), clock()
    if not Path(s.store.path).exists():
        raise _fail(f"no store at {s.store.path}")
    with open_read_only(s) as conn:
        if as_of is None:
            row = conn.execute(
                "SELECT max(session) FROM prices_daily WHERE known_at <= ?", [now]
            ).fetchone()
            if not row or row[0] is None:
                raise _fail("no stored prices")
            day = row[0]
        else:
            try:
                day = date.fromisoformat(as_of)
            except ValueError:
                raise _fail("--as-of must be YYYY-MM-DD") from None
        t = _t(day, now)
        if out is not None and out.suffix == ".md":
            raise _fail("--out is the CSV path (the .md goes beside it)")
        if ticker is not None:
            _detail(conn, ticker.upper(), t, echo)
            return
        _write_pack(conn, s, cfg, day, t, out or picks_dir(s, cfg) / f"pack-{day}.csv", echo)


def _detail(
    conn: duckdb.DuckDBPyConnection, ticker: str, t: datetime, echo: Callable[[str], None]
) -> None:
    ids = resolve_ids(conn, ticker, t.date(), t)
    if not ids:
        raise _fail(f"{ticker}: not in the store as of {t.date()}")
    facts = statement_facts_as_of(conn, t, ids)
    echo(f"{ticker} {ids}: stored fundamentals as of {t.date()}")
    if facts.height == 0:
        echo("  none stored")
    for r in facts.sort(["fact_name", "period_end"]).iter_rows(named=True):
        echo(
            f"  {r['fact_name']:<16} {r['period_end']} ({r['period_days']}d) {r['value']:,.0f} "
            f"{r['form']} known {r['known_at']:%Y-%m-%d}"
        )
    ciks = {
        c
        for (c,) in conn.execute(
            "SELECT cik FROM securities WHERE security_id = ANY(?)", [ids]
        ).fetchall()
    }
    filings = conn.execute(
        "SELECT form, filed_on, known_at FROM filing_index WHERE cik = ANY(?) AND known_at <= ? "
        "ORDER BY accepted_at DESC LIMIT 40",
        [sorted(ciks), t],
    ).fetchall()
    echo(f"stored filings ({len(filings)} shown, newest first)")
    for form, filed, known in filings:
        echo(f"  {filed} {form} known {known:%Y-%m-%d}")


def _write_pack(
    conn: duckdb.DuckDBPyConnection,
    s: Settings,
    cfg: PicksConfig,
    day: date,
    t: datetime,
    path: Path,
    echo: Callable[[str], None],
) -> None:
    rows = eligible_rows(conn, day, t, cfg)
    ids = sorted({r[0] for r in rows})
    since = date.fromordinal(day.toordinal() - HISTORY_DAYS)
    adj: dict[str, dict[date, float]] = {}
    opn: dict[str, dict[date, float]] = {}
    vol: dict[str, dict[date, float]] = {}
    frame = adjusted_prices_as_of(
        conn, t, ids, include_dividends=True, settings=s, sessions_from=since
    )
    for sid, session, close, volume, open_ in frame.select(
        "security_id", "session", "close", "volume", "open"
    ).iter_rows():
        adj.setdefault(sid, {})[session] = close
        opn.setdefault(sid, {})[session] = open_
        vol.setdefault(sid, {})[session] = volume
    acts: dict[str, list[tuple[str, date, float]]] = {}
    splits: dict[str, list[tuple[date, float]]] = {}
    for r in live_actions_as_of(conn, t, ids).iter_rows(named=True):
        if r["action_type"] in ("split", "dividend"):
            acts.setdefault(r["security_id"], []).append(
                (r["action_type"], r["ex_date"], r["ratio_or_amount"])
            )
        if r["action_type"] == "split":
            splits.setdefault(r["security_id"], []).append((r["ex_date"], r["ratio_or_amount"]))
    vol = {sid: split_adjusted_volumes(v, splits.get(sid, []), day) for sid, v in vol.items()}
    names = {
        r["security_id"]: (r["name"], r["cik"])
        for r in securities_as_of(conn, t, ids).iter_rows(named=True)
    }
    shares, _ = latest_shares_as_of(conn, t, ids, s)
    by_sec: dict[str, list[dict[str, object]]] = {}
    for r in (
        statement_facts_as_of(conn, t, ids)
        .filter(pl.col("fact_name").is_in(list(FACTS)))
        .iter_rows(named=True)
    ):
        by_sec.setdefault(r["security_id"], []).append(r)
    filings = {
        cik: (form, filed, known)
        for cik, form, filed, known in conn.execute(
            "SELECT cik, form, filed_on, known_at FROM filing_index WHERE known_at <= ? "
            "QUALIFY row_number() OVER (PARTITION BY cik ORDER BY accepted_at DESC, "
            "known_at DESC) = 1",
            [t],
        ).fetchall()
    }
    ciks = {sid: names.get(sid, ("", ""))[1] for sid in ids}
    pc = PackConfig()
    prev_close = session_close(previous_session(day))
    eight_ks, eight_k_source, filings_newest = _eight_ks(conn, t)
    other = _other_sources(
        conn, s, ids, ciks, {r[0]: r[1] for r in rows}, day, t, pc, eight_ks, prev_close
    )
    sic = {
        r["security_id"]: r["sic"]
        for r in classifications_as_of(conn, t, ids).iter_rows(named=True)
    }
    filings_latest, filings_stale = staleness(filings_newest, day, pc.filings_stale_days)
    registry = columns(pc)
    fields = [c.name for c in registry]
    screen_rows = _screen_rows(s, day)
    listed = screens.candidates_by_security(screen_rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    coverage = dict.fromkeys(("returns_12m", "market_cap", "any_fundamentals", "filing"), 0)
    seen_facts: set[str] = set()
    out_rows: list[dict[str, object]] = []
    for sid, tick, close, dv in rows:
        name, cik = names.get(sid, ("", ""))
        rets = trailing_returns(adj.get(sid, {}), day)
        row: dict[str, object] = {
            "ticker": tick, "name": name, "close": close, "dollar_volume": round(dv),
            "ret_1d": session_return(adj.get(sid, {}), day, 1),
            "gap": gap(opn.get(sid, {}), adj.get(sid, {}), day),
            "volume_ratio": volume_ratio(vol.get(sid, {}), day, cfg.liquidity_window),
            **{k: v for k, v in rets.items()},
            "from_52w_high": distance_from_high(adj.get(sid, {}), day),
        }  # fmt: skip
        row["exhaustion"] = exhausted(
            row["from_52w_high"], rets["ret_3m"],  # type: ignore[arg-type]
            pc.exhaustion_near_high, pc.exhaustion_ret_3m,
        )  # fmt: skip
        code = sic.get(sid)
        row["sic"], row["sic_division"] = code, sic_division(code)
        sh = shares.get(sid)
        if sh:
            moved = 1.0
            for kind, ex, ratio in acts.get(sid, []):
                if kind == "split" and sh[0] < ex <= day:
                    moved *= ratio
            row["market_cap"], row["shares_as_of"] = sh[1] * moved * close, sh[0]
        every = derive_statement_facts(_facts(by_sec.get(sid, [])), t)
        derived = latest_by_basis(every)
        if (q := quarter_trend(every, "revenue")) and q[1] > 0:
            row["revenue_qoq"] = q[0] / q[1] - 1
        if q := quarter_trend(every, "operating_cash_flow"):
            row["operating_cash_flow_qoq_change"] = q[0] - q[1]
        for (n, basis), f in derived.items():
            if basis in FACT_BASES.get(n, ()):
                p = f"{n}_{basis}"
                row[p], row[f"{p}_period_end"] = f.value, f.period_end
                row[f"{p}_period_days"], row[f"{p}_known_at"] = (
                    f.period_days,
                    f.known_at.astimezone(UTC).date(),
                )
                row[f"{p}_reason"] = f.reason
        seen_facts |= {n for n, _ in derived}
        fl = filings.get(cik)
        if fl:
            row["last_filing_form"], row["last_filing_date"] = fl[0], fl[1]
            row["last_filing_known_at"] = fl[2].astimezone(UTC).date()
        row["recent_actions"] = recent_actions(acts.get(sid, []), day)
        row.update(other.get(sid, {}))
        row["filings_latest_known_at"], row["filings_stale"] = (
            filings_latest,
            "stale" if filings_stale else "",
        )
        row["candidates"] = ";".join(listed.get(sid, []))
        coverage["returns_12m"] += rets["ret_12m"] is not None
        coverage["market_cap"] += sh is not None
        coverage["any_fundamentals"] += bool(derived)
        coverage["filing"] += fl is not None
        out_rows.append(row)
    screen = candidate_screen(
        [
            ScreenRow(
                str(r["ticker"]),
                r["ret_1d"],  # type: ignore[arg-type]
                r["volume_ratio"],  # type: ignore[arg-type]
                int(r.get("n_8k_today") or 0),  # type: ignore[call-overload]
            )
            for r in out_rows
        ],
        pc.screen_per_list,
    )
    by_ticker = {str(r["ticker"]): r for r in out_rows}
    for rank, (name, _) in enumerate(screen, 1):
        by_ticker[name]["screen_rank"] = rank
    unregistered = sorted({k for r in out_rows for k in r} - set(fields))
    if unregistered:  # every column is described in the registry before it is written
        raise _fail(f"pack columns not in the registry (picks/pack.py columns): {unregistered}")
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(out_rows)
    price_row = conn.execute(
        "SELECT max(session) FROM prices_daily WHERE known_at <= ?", [t]
    ).fetchone()
    edgar = conn.execute(
        "SELECT max(known_at) FROM filing_index WHERE known_at <= ?", [t]
    ).fetchone()
    stmt = conn.execute(
        "SELECT max(known_at) FROM statement_facts WHERE known_at <= ?", [t]
    ).fetchone()
    held, holds_unknown = _holdings(conn, s, cfg, day, t)
    stale_note = f", STALE (more than {pc.filings_stale_days} days before {day})"
    sources, tbill = _source_ages(
        conn, s, day, t, pc,
        f"{eight_k_source}; newest {filings_latest}{stale_note if filings_stale else ''}",
    )  # fmt: skip
    events = (
        _events(conn, cfg, rows, adj, vol, names, day, t, eight_ks)
        if cfg.profile.event_section
        else ""
    )
    events = screen_section(screen, by_ticker, len(rows), pc.screen_per_list) + events
    memory_md = _memory_text(s, cfg, t)
    columns_path = path.with_suffix(".columns.md")
    short_cols, full_cols = columns_files(
        registry, out_rows, _source_states(conn, s, day, t, pc, filings_newest),
        columns_path.name, day,
    )  # fmt: skip
    md = summary(
        as_of=day, n_universe=len(rows), price_session=price_row[0] if price_row else None,
        edgar_known_at=edgar[0] if edgar else None, facts_known_at=stmt[0] if stmt else None,
        coverage=coverage, missing_facts=[n for n in FACTS if n not in seen_facts], held=held,
        holds_unknown=holds_unknown,
        sources=sources,
        tbill=tbill, book=cfg.book, events=events, screens=_screens_text(screen_rows, day),
        memory=memory_md, columns=short_cols,
    )  # fmt: skip
    columns_path.write_text(full_cols, encoding="utf-8")
    path.with_suffix(".md").write_text(md, encoding="utf-8")
    memory_file = path.with_suffix(".memory.md")
    if memory_md:  # the exact section text, for the desk manifest's memory_sha256
        memory_file.write_text(memory_md, encoding="utf-8")
    else:  # a leftover from an earlier run with the section on must not be hashed
        memory_file.unlink(missing_ok=True)
    echo(f"{len(rows)} securities -> {path}\n{path.with_suffix('.md')}")
    echo(md)


def _screen_rows(s: Settings, day: date) -> list[dict[str, object]]:
    """The screen lists recorded for `day`, chain checked. Read, never computed: the record
    written the night of `day` is the one the book and the analyst use (#3789)."""
    try:
        return screens.recorded(screens.screens_path(s.store.path), day)
    except record.RecordError as exc:
        raise _fail(f"the screen record is refused: {exc}") from None


def _memory_text(s: Settings, cfg: PicksConfig, t: datetime) -> str:
    """The research-findings section, or "" while `cfg.memory_section` is off (#3915). A
    missing register is an empty section; a broken chain refuses the pack."""
    if not cfg.memory_section:
        return ""
    path = findings.findings_path(s.store.path)
    try:
        rows = findings.verified_rows(path) if path.exists() else []
    except record.RecordError as exc:
        raise _fail(f"the findings register is refused: {exc}") from None
    return memory.memory_section(
        rows, t, max_lines=cfg.memory_max_lines, statement_chars=cfg.memory_statement_chars
    )


def _screens_text(rows: list[dict[str, object]], day: date) -> str:
    if not rows:
        return f"no screen list was recorded for {day}; the candidates column is empty"
    return "\n".join(
        f"{r['screen_id']}: {len(r['candidates'])} "  # type: ignore[arg-type]
        f"{'AVOID names' if screens.is_avoid(r) else 'candidates'}, "
        f"spec {str(r['spec_sha256'])[:12]}"
        for r in rows
    )


def _holdings(
    conn: duckdb.DuckDBPyConnection, s: Settings, cfg: PicksConfig, day: date, t: datetime
) -> tuple[list[Holding], bool]:
    lists = [x for x in record.stored_lists(picks_dir(s, cfg)) if x.list_date < day]
    if not lists:
        return [], False
    names = sorted({p.ticker for x in lists for p in x.picks})
    sid_of = {n: resolve_ids(conn, n, lists[0].list_date, t) for n in names}
    ids = sorted({i for v in sid_of.values() for i in v})
    since = lists[0].list_date
    # the score's basis: split-adjusted, dividends included (adjusted open and close)
    frame = adjusted_prices_as_of(
        conn, t, ids, include_dividends=True, settings=s, sessions_from=since
    )
    opens: dict[str, dict[date, float]] = {}
    closes: dict[str, dict[date, float]] = {}
    ticker_of = {i: n for n, v in sid_of.items() for i in v}
    for sid, session, o, c in frame.select("security_id", "session", "open", "close").iter_rows():
        opens.setdefault(ticker_of[sid], {})[session] = o
        closes.setdefault(ticker_of[sid], {})[session] = c
    costs, qty = _fill_costs(picks_dir(s, cfg), cfg.book, t)
    # the book's recorded fills decide what is held; a listed name without one is not held
    return (
        holdings(
            lists,
            {x.list_date: next_session(x.list_date) for x in lists},
            opens,
            closes,
            day,
            cfg.profile.max_hold_sessions,
            costs,
            qty,
        ),
        qty is None,
    )


def _fill_costs(
    directory: Path, book: str, t: datetime
) -> tuple[dict[str, float], dict[str, float] | None]:
    """The book's recorded average fill price per open name, known by `t` (the fallback
    entry price when the entry session's bars are not stored yet). A missing record gives
    no fills: the pack then says the price is not yet available. A record that exists but
    cannot be read gives `None` for the second value (holdings unknown), so the pack never
    reads every name as listed and not yet filled when the truth is it cannot tell (#3956).
    A record the reader would skip lines of (not UTF-8, torn, or a row missing a field) is
    unreadable too: `fills_file_problem` is the reader's own check, so the two agree."""
    path = directory / reconcile.FILLS
    if not path.exists():
        return {}, {}
    if reconcile.fills_file_problem(directory, book):
        return {}, None
    try:
        sent = {x.client_order_id: x.symbol for x in reconcile.sent_orders(directory, book)}
        fills = journal.fill_rows(reconcile.recorded_fills(directory, book, t), sent)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, record.RecordError):
        return {}, None
    held = journal.holdings(fills, None, t.date())
    return {s: h.avg_cost for s, h in held.items()}, {s: h.shares for s, h in held.items()}


def _events(
    conn: duckdb.DuckDBPyConnection,
    cfg: PicksConfig,
    rows: list[tuple[str, str, float, float]],
    adj: dict[str, dict[date, float]],
    vol: dict[str, dict[date, float]],
    names: dict[str, tuple[str, str]],
    day: date,
    t: datetime,
    eight_ks: dict[str, list[tuple[datetime, str]]],
) -> str:
    """The event section: movers and volume spikes from the eligible universe's bars, 8-Ks
    accepted since the previous session's close, and earnings-related filings in the last
    `cfg.earnings_sessions` sessions. Every row is read with `known_at <= t`."""
    tick = {r[0]: r[1] for r in rows}
    moves = {}
    for label, n in (("1-day", 1), ("5-day", 5)):
        got = {
            tick[sid]: r
            for sid in tick
            if (r := session_return(adj.get(sid, {}), day, n)) is not None
        }
        moves[label] = movers(got, cfg.event_top_n)
    ratios = {
        tick[sid]: x
        for sid in tick
        if (x := volume_ratio(vol.get(sid, {}), day, cfg.liquidity_window)) is not None
        and x >= cfg.volume_spike_ratio
    }
    spikes = sorted(ratios.items(), key=lambda kv: (-kv[1], kv[0]))[: cfg.event_top_n]
    by_cik: dict[str, list[str]] = {}
    for sid, tk in tick.items():
        by_cik.setdefault(names.get(sid, ("", ""))[1], []).append(tk)
    since = session_close(previous_session(day))
    back = day
    for _ in range(cfg.earnings_sessions):
        back = previous_session(back)
    window = session_close(back)

    def of(cik: str) -> list[str]:
        return by_cik.get(cik, [])

    filings: dict[str, str] | None = None
    earnings: dict[str, str] | None = None
    try:
        ev = filing_events_as_of(conn, t, forms=["8-K"])
    except duckdb.CatalogException:
        ev = None
    if ev is not None and ev.height:
        filings, earnings = {}, {}
        codes = set(cfg.earnings_items)
        for row in ev.iter_rows(named=True):
            items = {c for c in row["items"].split(",") if c}
            for tk in set(of(row["cik"])):
                if row["known_at"] > since:
                    filings[tk] = ",".join(sorted({*filings.get(tk, "").split(","), *items} - {""}))
                if row["known_at"] > window and items & codes:
                    earnings[tk] = f"8-K item {','.join(sorted(items & codes))}"
    try:
        idx = conn.execute(
            "SELECT DISTINCT cik, form FROM filing_index WHERE accepted_at > ? AND known_at <= ? "
            "AND form = ANY(?)",
            [window, t, list(cfg.earnings_forms)],
        ).fetchall()
    except duckdb.CatalogException:
        idx = []
    if filings is None and eight_ks:  # no `filing_events` rows: the index knows 8-Ks, not items
        filings = {}
        for cik, evs in eight_ks.items():
            if any(k > since for k, _ in evs):
                for tk in set(of(cik)):
                    filings[tk] = "8-K (items not stored)"
    if idx and earnings is None:
        earnings = {}
    for cik, form in idx:
        for tk in set(of(cik)):
            prior = f"{earnings[tk]}; " if earnings and tk in earnings else ""
            if earnings is not None:
                earnings[tk] = f"{prior}{form}"
    return events_section(
        as_of=day,
        n_universe=len(rows),
        moves=moves,
        spikes=spikes,
        spike_ratio=cfg.volume_spike_ratio,
        filings_8k=filings,
        since=since,
        earnings=earnings,
        earnings_sessions=cfg.earnings_sessions,
    )


_GATED = (
    "Form 4 and parsed 13D readers are off (`events.sec_forms_read_enabled` is false, the "
    "owner's gate)"
)
#: How `n_13d_90d` is counted (#4108), printed with the sources in the pack .md.
_13D_SOURCE = (
    "13D counts (n_13d_90d) come from: parsed sec_filing_events rows where an accession is "
    "parsed (its subjects only), else filing_index (one per accession, under each listed "
    "company except the CIK the accession number is issued to, the submitter; the index does "
    "not mark subject and filer, so a filer in the universe that filed through an agent is "
    "counted too)"
)


def _13d_forms(s: Settings) -> list[str]:
    """The configured 13D form names (`events.sec_forms` entries naming 13D)."""
    return [f for f in s.events.sec_forms if "13D" in f.upper()]


def _other_sources(
    conn: duckdb.DuckDBPyConnection,
    s: Settings,
    ids: list[str],
    ciks: dict[str, str],
    tick: dict[str, str],
    day: date,
    t: datetime,
    pc: PackConfig,
    eight_ks: dict[str, list[tuple[datetime, str]]],
    prev_close: datetime,
) -> dict[str, dict[str, object]]:
    """Per-security columns from Form 4, 8-K events, 13D, delistings and borrow status,
    each through its as-of reader; a source that is off or empty adds nothing."""
    by_cik: dict[str, list[str]] = {}
    for sid, cik in ciks.items():
        by_cik.setdefault(cik, []).append(sid)
    out: dict[str, dict[str, object]] = {sid: {} for sid in ids}
    wanted = set(by_cik)
    parsed_13d: dict[str, dict[str, datetime]] = {}
    parsed_subjects: dict[str, set[str]] = {}
    try:
        f4: dict[str, list[Form4Row]] = {}
        f4_rows = sec_form4_transactions_as_of(conn, t, settings=s).filter(form4_original_expr())
        for r in f4_rows.iter_rows(named=True):
            # originals only: a 4/A restates its original's lines, not a second trade
            if r["issuer_cik"] in wanted:
                f4.setdefault(r["issuer_cik"], []).append(
                    Form4Row(
                        r["filer_cik"], r["transaction_code"], r["acquired_disposed"],
                        float(r["shares"]), None if r["price"] is None else float(r["price"]),
                        r["transaction_date"],
                    )
                )  # fmt: skip
        newest = sec_form4_newest_known_at(conn, t)
        latest, stale = staleness(newest, day, pc.form4_stale_days)
        for cik, rows in f4.items():
            for sid in by_cik[cik]:
                out[sid].update(insider_net(rows, day))
                for days in (pc.insider_short_days, pc.insider_long_days):
                    out[sid].update(insider_flow(rows, day, days))
                out[sid]["form4_latest_known_at"] = latest
                out[sid]["form4_stale"] = "stale" if stale else ""
        for r in sec_filing_events_as_of(conn, t, _13d_forms(s), settings=s).iter_rows(named=True):
            parsed_subjects.setdefault(r["accession"], set()).add(r["subject_cik"])
            if r["subject_cik"] in wanted:
                parsed_13d.setdefault(r["subject_cik"], {})[r["accession"]] = r["known_at"]
    except PermissionError:
        pass
    # per accession (#4108): a parsed accession counts for its parsed subjects only; any
    # other accession counts from the filing index's rows
    d13 = _index_13ds(conn, t, _13d_forms(s), wanted)
    for cik in d13:
        d13[cik] = {a: k for a, k in d13[cik].items() if cik in parsed_subjects.get(a, {cik})}
    for cik, accs in parsed_13d.items():
        d13.setdefault(cik, {}).update(accs)
    for cik, accs in d13.items():
        n = sum((day - k.astimezone(UTC).date()).days < 90 for k in accs.values())
        if n:
            for sid in by_cik[cik]:
                out[sid]["n_13d_90d"] = n
    for cik, evs in eight_ks.items():
        for sid in by_cik.get(cik, []):
            out[sid]["n_8k_30d"], out[sid]["items_8k_30d"] = recent_filings(evs, day, 30)
            out[sid]["n_8k_today"] = filings_since([k for k, _ in evs], prev_close, t)
    for r in delistings_as_of(conn, t, ids).iter_rows(named=True):
        out[r["security_id"]]["delisting"] = f"{r['form']} effective {r['effective_on']}"
    bs = {
        r["symbol"]: r
        for r in borrow_status_as_of(conn, t, sorted(set(tick.values()))).iter_rows(named=True)
    }
    for sid, tk in tick.items():
        if tk in bs:
            out[sid]["shortable"], out[sid]["easy_to_borrow"] = (
                bs[tk]["shortable"],
                bs[tk]["easy_to_borrow"],
            )
    return out


def _index_8ks(conn: duckdb.DuckDBPyConnection, t: datetime) -> dict[str, list[datetime]]:
    """cik -> acceptance instants of the 8-Ks (and 8-K/As) the filing index knew by `t`. The
    index holds no item codes; it is the fallback while `filing_events` is empty."""
    try:
        got = accepted_by_forms(conn, ["8-K", "8-K/A"], t)
    except duckdb.CatalogException:
        return {}
    out: dict[str, list[datetime]] = {}
    for cik, _, accepted in got:
        out.setdefault(cik, []).append(accepted)
    return out


def _index_13ds(
    conn: duckdb.DuckDBPyConnection, t: datetime, forms: list[str], wanted: set[str]
) -> dict[str, dict[str, datetime]]:
    """cik -> {accession: acceptance instant} of the 13Ds the filing index knew by `t`,
    under each company in `wanted` it lists the accession for, except the CIK the accession
    number is issued to (its 10-digit prefix: the submitter, never the subject)."""
    try:
        got = accepted_by_forms(conn, forms, t, wanted)
    except duckdb.CatalogException:
        return {}
    out: dict[str, dict[str, datetime]] = {}
    for cik, accession, accepted in got:
        if accession.split("-")[0] != cik.strip().zfill(10):
            out.setdefault(cik, {})[accession] = accepted
    return out


def _eight_ks(
    conn: duckdb.DuckDBPyConnection, t: datetime
) -> tuple[dict[str, list[tuple[datetime, str]]], str, datetime | None]:
    """cik -> (known_at, items) of each 8-K known by `t` (one row per accession), the table
    it came from, and the newest `known_at`. `filing_events` carries the item codes and is
    read first; `sec_filing_events` holds ownership filings (13D, Form 3/4/5) with no item
    codes and is never a source of 8-Ks."""
    try:
        ev = filing_events_as_of(conn, t)
    except duckdb.CatalogException:
        ev = None
    out: dict[str, list[tuple[datetime, str]]] = {}
    if ev is not None and ev.height:
        seen: set[tuple[str, str]] = set()
        for r in ev.iter_rows(named=True):
            if (r["cik"], r["accession"]) not in seen:
                seen.add((r["cik"], r["accession"]))
                out.setdefault(r["cik"], []).append((r["known_at"], r["items"]))
        source = "filing_events"
    else:
        out = {c: [(k, "") for k in ks] for c, ks in _index_8ks(conn, t).items()}
        source = "filing_index, counts only (filing_events holds no rows, so no item codes)"
    newest = max((k for v in out.values() for k, _ in v), default=None)
    return out, (source if out else "none: no 8-K rows in filing_events or filing_index"), newest


def _source_states(
    conn: duckdb.DuckDBPyConnection,
    s: Settings,
    day: date,
    t: datetime,
    pc: PackConfig,
    filings_newest: datetime | None,
) -> dict[str, str]:
    """The note each gated or aged source puts on its columns in the columns file: SOURCE
    OFF when the owner's read gate is off or the table is missing, STALE when its newest row
    known at `t` is older than the configured age (or there is none)."""

    def stale(latest: datetime | None, days: int) -> str | None:
        known, old = staleness(latest, day, days)
        if latest is None:
            return "STALE: no row stored"
        if not old:
            return None
        return f"STALE: newest known_at {known}, more than {days} days before {day}"

    out: dict[str, str] = {}
    if (note := stale(filings_newest, pc.filings_stale_days)) is not None:
        out["8k"] = note
    if not s.events.sec_forms_read_enabled:
        off = "SOURCE OFF: events.sec_forms_read_enabled is false"
        return out | {"form4": off, "13d": off}

    def newest_form4() -> datetime | None:
        # through the as-of reader, so a clock-suspect Form 4 reads at its later time (#3864)
        rows = sec_form4_transactions_as_of(conn, t, settings=s)
        return max(rows["known_at"].to_list(), default=None)

    def newest_13d() -> datetime | None:
        # through the as-of reader, so a clock-suspect 13D reads at its later time (#3864)
        rows = sec_filing_events_as_of(conn, t, _13d_forms(s), settings=s)
        return max(rows["known_at"].to_list(), default=None)

    readers: tuple[tuple[str, Callable[[], datetime | None], int], ...] = (
        ("form4", newest_form4, pc.form4_stale_days),
        ("13d", newest_13d, pc.filings_stale_days),
    )
    for key, read, days in readers:
        try:
            newest = read()
        except duckdb.CatalogException:
            out[key] = "SOURCE OFF: no such table in this store"
            continue
        if (note := stale(newest, days)) is not None:
            out[key] = note
    return out


def _source_ages(
    conn: duckdb.DuckDBPyConnection,
    s: Settings,
    day: date,
    t: datetime,
    pc: PackConfig,
    eight_k_source: str,
) -> tuple[list[str], str]:
    """One line per source table: populated or not, the latest `known_at`, and STALE when
    that is more than the configured age before the as-of day."""
    ages = {
        "sec_form4_transactions": pc.form4_stale_days,
        "sec_filing_events": pc.filings_stale_days,
        "filing_events": pc.filings_stale_days,
    }
    lines = []
    for table in (
        "filing_events", "sec_form4_transactions", "sec_filing_events", "delistings",
        "borrow_status", "rates",
    ):  # fmt: skip
        try:
            row = conn.execute(
                f"SELECT count(*), max(known_at) FROM {table} WHERE known_at <= ?", [t]
            ).fetchone()
        except duckdb.CatalogException:
            lines.append(f"{table}: no such table in this store")
            continue
        n, latest = row if row else (0, None)
        stamp = f"latest known_at {latest.astimezone(UTC).date()}" if latest else "empty"
        if latest and table in ages and staleness(latest, day, ages[table])[1]:
            stamp += (
                f", STALE (more than {ages[table]} days before {day}; the columns still show it)"
            )
        lines.append(f"{table}: {n} rows, {stamp}")
    lines.append(f"8-K counts (n_8k_today, n_8k_30d) come from: {eight_k_source}")
    lines.append(_13D_SOURCE)
    if not s.events.sec_forms_read_enabled:
        lines.append(_GATED + "; the Form 4 columns are left empty, n_13d_90d reads the index")
    lines.append("not stored, so not shown: short interest, options, analyst data, news")
    try:
        rates = rates_as_of(conn, t, "DTB3")
    except duckdb.CatalogException:
        return lines, ""
    if rates.height == 0:
        return lines, ""
    last = rates.row(rates.height - 1, named=True)
    return lines, (
        f"DTB3 {last['value']}% for {last['observation_date']} "
        f"(known {last['known_at'].astimezone(UTC).date()})"
    )
