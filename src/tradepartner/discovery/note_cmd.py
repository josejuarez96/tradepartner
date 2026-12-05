"""`tradepartner discovery weekly-note`: the read-only edge of the weekly note.

Reads what already exists: each book's prediction ledger (only rows known by the run time),
the findings register, attribution, nightly status and the picks scoreboard. A source that
cannot be read becomes a line under "Open questions and data gaps"; a broken chain also goes
first under "Needs you". The one write is the note file, written whole to a uniquely named
temporary file and moved into place, so overlapping runs never leave half a note.
Wording and numbers live in `note.py`."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import median

import duckdb

from tradepartner.config import Settings
from tradepartner.dashboard import desk_data
from tradepartner.discovery import attribution as at
from tradepartner.discovery import attribution_cmd, nightly, note, records
from tradepartner.picks import journal, journal_exec, journal_risk
from tradepartner.picks import ledger as lg
from tradepartner.picks.commands import load_series, picks_dir
from tradepartner.picks.record import RecordError
from tradepartner.picks.rules import PicksConfig, Refused
from tradepartner.store.db import StoreLockedError, configure_connection, open_read_only

NOTES_DIR = "notes"
_READ_ERRORS = (
    RecordError,
    Refused,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    duckdb.Error,
    StoreLockedError,
)


def notes_dir(s: Settings) -> Path:
    """Where notes are written: the discovery folder beside the store."""
    return nightly.store_folder(s) / nightly.DiscoveryConfig().discovery_dir / NOTES_DIR


def _known(row: dict[str, object], now: datetime) -> bool:
    return datetime.fromisoformat(str(row["known_at"])) <= now


def matched_clusters(analyst: list[lg.Scored], unpicked: list[lg.Scored]) -> int:
    """Independent clusters among the rows the paired difference uses: those whose
    (screen, date) cell holds both an analyst row and an unpicked row."""
    cells = {(r.pred.screen, r.pred.asof) for r in analyst} & {
        (r.pred.screen, r.pred.asof) for r in unpicked
    }
    return note.clusters(
        [r.pred for r in [*analyst, *unpicked] if (r.pred.screen, r.pred.asof) in cells]
    )


def read_ledger(
    directory: Path, book: str, now: datetime, cfg: note.NoteConfig
) -> note.LedgerView | None:
    """One book's ledger as known at `now`; None when it has no predictions file."""
    if not (directory / lg.PREDICTIONS).exists():
        return None
    since = now - timedelta(days=cfg.look_back_days)
    preds = [p for p in lg.predictions(directory) if p.known_at <= now]
    res = [r for r in lg.resolutions(directory) if _known(r, now)]
    last = lg.latest_resolution(res)
    replaced = {p.corrects for p in preds if p.corrects}
    live = [p for p in preds if p.id not in replaced]
    scored: list[lg.Scored] = []
    unresolvable = resolved_week = 0
    for p in live:
        row = last.get(p.id)
        if row is None:
            continue
        if row["status"] == "resolved":
            scored.append(lg.Scored(p, float(str(row["excess"]))))
            resolved_week += datetime.fromisoformat(str(row["known_at"])) > since
        else:
            unresolvable += 1
    by_source: list[tuple[str, note.Figure]] = []
    for src in lg.SOURCES:
        rows = [r for r in scored if r.pred.source == src]
        if rows:
            st = lg.stat(rows)
            by_source.append((src, note.Figure(st.n, st.clusters, st.mean_excess or 0.0, st.se)))
    analyst = [r for r in scored if r.pred.source == "analyst"]
    unpicked = [r for r in scored if r.pred.source == "screen"]
    diff, se, _dates, n_a, n_b = lg.paired_difference(analyst, unpicked)
    kept = [p for p in live if p.source == "analyst"]
    cut = [p for p in live if p.source == "skeptic_cut"]
    return note.LedgerView(
        book=book,
        live=len(live),
        made=sum(p.known_at > since for p in live),
        resolved_total=len(scored),
        resolved_week=resolved_week,
        unresolvable=unresolvable,
        by_source=tuple(by_source),
        paired=(
            note.Paired(diff, se, matched_clusters(analyst, unpicked), n_a, n_b)
            if diff is not None
            else None
        ),
        agreement=note.Agreement(
            len(kept),
            len(cut),
            note.figure_of([*kept, *cut], [1.0] * len(kept) + [0.0] * len(cut)),
        ),
    )


def _effective(shares: list[float]) -> float:
    """Effective number of names: 1 over the sum of squared shares of the absolute shares."""
    total = sum(abs(x) for x in shares)
    return 1.0 / sum((abs(x) / total) ** 2 for x in shares) if total > 0 else 0.0


def _risk_view(row: dict[str, object]) -> note.RiskView | None:
    names = [n for n in row.get("names") or [] if isinstance(n, dict)]  # type: ignore[attr-defined]
    if not names:
        return None
    sample = all(n.get("risk_sample_corr") is not None for n in names)
    key = "risk_sample_corr" if sample else "risk_zero_corr"
    if any(n.get(key) is None for n in names):
        return None
    top_w = max(names, key=lambda n: float(n["weight_share"] or 0.0))
    top_r = max(names, key=lambda n: abs(float(n[key])))
    return note.RiskView(
        date.fromisoformat(str(row["list_date"])),
        len(names),
        (str(top_w["symbol"]), float(top_w["weight_share"] or 0.0)),
        (str(top_r["symbol"]), abs(float(top_r[key]))),
        _effective([float(n["weight_share"] or 0.0) for n in names]),
        _effective([float(n[key]) for n in names]),
        "sample correlations" if sample else "zero correlations",
    )


def read_journal(directory: Path, now: datetime) -> list[dict[str, object]]:
    """The book's journal rows known by `now`, chain verified (RecordError when broken)."""
    return [r for r in journal.rows(directory) if _known(r, now)]


def read_management(
    rows: list[dict[str, object]], book: str, now: datetime, cfg: note.NoteConfig
) -> note.ManagementView:
    """One book's management view from its journal rows known by `now` (pure)."""
    since = now - timedelta(days=cfg.look_back_days)
    risks = [r for r in rows if r["row"] == journal_risk.RISK]
    # only names the book held: not random controls, skeptic cuts or unpicked candidates
    paths = [r for r in rows if r["row"] == journal_risk.PATH and r.get("traded") is True]
    counts: dict[str, list[int]] = {}
    for r in rows:
        if r["row"] != journal.INTERVENTION:
            continue
        c = counts.setdefault(str(r["code"]), [0, 0])
        c[1] += 1
        c[0] += datetime.fromisoformat(str(r["known_at"])) > since

    def med(key: str, of: list[dict[str, object]] = paths) -> float | None:
        xs = [float(str(r[key])) for r in of if r.get(key) is not None]
        return median(xs) if xs else None

    falls = [r for r in rows if r["row"] == journal_exec.SHORTFALL]
    # medians over clean rows only: measured against the list for that session, with no
    # dividend ex in the window (prices are not dividend-adjusted)
    measured = [r for r in falls if r.get("status") == "measured"]
    clean = [
        r
        for r in measured
        if r.get("decision_relation") == "the list for this session"
        and not r.get("dividend_in_window")
    ]
    exits: dict[str, int] = {}
    for r in rows:
        if r["row"] == journal_exec.EXIT:
            k = str(r.get("exit_kind"))
            exits[k] = exits.get(k, 0) + 1
    return note.ManagementView(
        book,
        _risk_view(risks[-1]) if risks else None,
        tuple((c, w, n) for c, (w, n) in sorted(counts.items())),
        len(paths),
        len({str(r["asof"]) for r in paths}),
        med("mae"),
        med("mfe"),
        med("realized_daily_vol"),
        shortfalls=len(clean),
        unmeasured=len(falls) - len(clean),
        shortfall_bps=(
            med("overnight_delay_bps", clean),
            med("execution_bps", clean),
            med("missed_exposure_bps", clean),
        ),
        account=str(measured[-1].get("account", "")) if measured else "",
        exits=tuple(sorted(exits.items())),
    )


def read_invested(
    rows: list[dict[str, object]], store_path: str, now: datetime
) -> journal_risk.InvestedReturn | None:
    """The book's return on invested capital beside SPY, from its snapshots and the stored
    SPY closes known by `now`; None without snapshots or SPY bars."""
    snaps = [r for r in rows if r["row"] == journal.SNAPSHOT]
    if len(snaps) < 2 or not Path(store_path).exists():
        return None
    first = date.fromisoformat(str(min(str(r["session"]) for r in snaps)))
    with duckdb.connect(store_path, read_only=True) as conn:
        configure_connection(conn)
        spy = load_series(conn, ["SPY"], first, now).closes.get("SPY", {})
    return journal_risk.invested_return(snaps, spy)


def attribution_view(
    rows: list[at.Row], left: dict[str, int], book: str, cfg: note.NoteConfig
) -> note.AttributionView:
    """The all-rows parts (each with n and n_independent) and the hotspot questions."""
    acfg = at.AttributionConfig(min_group_n=cfg.min_group_n)
    parts: list[tuple[str, note.Figure]] = []
    if rows:
        total = at.summarise("all", "all", rows)
        parts.append(
            (
                "total (direction-adjusted return)",
                note.Figure(
                    total.total.n,
                    note.clusters([r.pred for r in rows]),
                    total.total.mean,
                    total.total.se,
                ),
            )
        )
        for label, m in total.forecast.items():
            have = [r.pred for r in rows if any(s.label == label for s in r.steps)]
            parts.append((label, note.Figure(m.n, note.clusters(have), m.mean, m.se)))
    groups, _ = at.attribute(rows, acfg)
    tag_of = {"all": lambda _p: "all", **at.tags(acfg)}
    spots: list[str] = []
    for h in at.hotspots(groups, acfg):
        members = [
            r.pred
            for r in rows
            if tag_of[h.tag](r.pred) == h.value and any(s.label == h.part for s in r.steps)
        ]
        fig = note.Figure(h.n, note.clusters(members), h.mean, abs(h.mean / h.t) if h.t else None)
        spots.append(
            f"{h.tag}={lg.inert(h.value, 24)} {h.part}: {note.show(fig, cfg)} (t={h.t:+.1f})"
        )
    return note.AttributionView(
        book, len(rows), left["unresolved"], left["unattributable"], tuple(parts), tuple(spots)
    )


def read_findings(path: Path, now: datetime) -> list[note.FindingLine]:
    """Findings known by `now`, with each status derived from the rows known by `now`."""
    rows = [r for r in records.verified_rows(path) if _known(r, now)]
    out = []
    for r in rows:
        if r["row"] != "finding":
            continue
        n_ev, n_ind = r.get("n_events"), r.get("n_independent")
        out.append(
            note.FindingLine(
                id=str(r["id"]),
                status=records.derive_status(rows, str(r["id"])),
                kind=str(r["kind"]),
                target=str(r["target"]),
                statement=str(r["statement"]),
                n_events=int(n_ev) if isinstance(n_ev, int | float) else None,
                n_independent=int(n_ind) if isinstance(n_ind, int | float) else None,
                known_at=datetime.fromisoformat(str(r["known_at"])),
                looks_total=int(r.get("looks_total") or 0),  # type: ignore[call-overload]
                engine=str(r.get("engine", "explore")),
            )
        )
    return out


def findings_gaps(path: Path, now: datetime) -> list[str]:
    """Every data gap named by a finding known by `now` (a gap is a question for the owner)."""
    gaps: list[str] = []
    for r in records.verified_rows(path):
        if r["row"] == "finding" and _known(r, now):
            gaps += [f"data gap: {lg.inert(str(g), 160)}" for g in r.get("data_gaps") or []]  # type: ignore[attr-defined]
    return gaps


def gather(
    settings: Callable[[], Settings], clock: Callable[[], datetime], cfg: note.NoteConfig
) -> note.NoteData:
    """Read every source once; whatever cannot be read is named, never raised."""
    s, now = settings(), clock()
    pcfg = PicksConfig()
    needs: list[str] = []
    unread: list[str] = []
    gaps: list[str] = []

    def failed(what: str, err: Exception, *, broken: bool = False) -> None:
        text = f"{what} could not be read: {lg.inert(str(err), 200)}"
        (needs if broken else unread).append(text)

    ledgers, attributions = [], []
    for book in pcfg.books:
        directory = picks_dir(s, pcfg.select(book))
        try:
            view = read_ledger(directory, book, now, cfg)
        except RecordError as err:
            failed(f"ledger {book}", err, broken=True)
            continue
        except _READ_ERRORS as err:
            failed(f"ledger {book}", err)
            continue
        if view is None:
            unread.append(f"book {book} has no predictions yet")
            continue
        ledgers.append(view)
        if not Path(s.store.path).exists():
            unread.append(
                f"no store at {lg.inert(s.store.path, 200)}, so attribution of book {book} "
                "is not read"
            )
            continue
        try:
            with open_read_only(s) as conn:
                rows, left = attribution_cmd.read_rows(
                    conn, directory, pcfg.select(book), at.AttributionConfig(), now
                )
            attributions.append(attribution_view(rows, left, book, cfg))
        except _READ_ERRORS as err:
            failed(f"attribution {book}", err)

    management: list[note.ManagementView] = []
    invested: dict[str, str] = {}
    for book in pcfg.books:
        directory = picks_dir(s, pcfg.select(book))
        if not journal.journal_path(directory).exists():
            continue
        try:
            jrows = read_journal(directory, now)
            management.append(read_management(jrows, book, now, cfg))
            inv = read_invested(jrows, s.store.path, now)
            if inv is not None:
                invested[book] = note.invested_line(inv)
        except RecordError as err:
            failed(f"journal {book}", err, broken=True)
        except _READ_ERRORS as err:
            failed(f"journal {book}", err)

    books: list[note.BookLine] = []
    pending_books: list[tuple[str, date]] = []
    if Path(s.store.path).exists():
        try:
            base = PicksConfig()
            with open_read_only(s) as conn:
                views = desk_data.build_desk(conn, s, now)
                pending_books = desk_data.pending_books(
                    conn, s, picks_dir(s, base), base.book_id,
                    [v.book_id for v in views], now,
                )  # fmt: skip
            for v in views:
                bench = v.benchmarks[0] if v.benchmarks else None
                dd = f"drawdown {desk_data.pct(v.book.drawdown, signed=False)}" + (
                    f" against {bench.name} {desk_data.pct(bench.drawdown, signed=False)}"
                    if bench
                    else ""
                )
                name = next(
                    (n for n, p in pcfg.books.items() if v.book_id in (p.account, p.subdir)), ""
                )
                books.append(
                    note.BookLine(
                        v.book_id,
                        desk_data.sentence(v),
                        dd,
                        _switch(s, v.book_id),
                        invested.get(name, ""),
                    )
                )
        except _READ_ERRORS as err:
            failed("the picks scoreboard", err)
    else:
        unread.append(
            f"no store at {lg.inert(s.store.path, 200)}, so the picks scoreboard is not read"
        )

    findings: list[note.FindingLine] = []
    path = records.findings_path(s.store.path)
    if path.exists():
        try:
            findings = read_findings(path, now)
            gaps = findings_gaps(path, now)
        except RecordError as err:
            failed("the findings register", err, broken=True)
        except _READ_ERRORS as err:
            failed("the findings register", err)
    else:
        unread.append("no findings register yet")

    try:
        ok, text = nightly.status_line(s, lambda: now)
    except Exception as exc:  # a status that cannot be computed is itself the news
        ok, text = False, f"discovery status failed: {lg.inert(str(exc), 200)}"
    return note.NoteData(
        now=now,
        session=now.astimezone(nightly.NEW_YORK).date(),
        books=tuple(books),
        pending_books=tuple(pending_books),
        ledgers=tuple(ledgers),
        attributions=tuple(attributions),
        management=tuple(management),
        findings=tuple(findings),
        data_gaps=tuple(gaps),
        needs=tuple(needs),
        unread=tuple(unread),
        status_text=text,
        status_ok=ok,
    )


def _switch(s: Settings, view_book: str) -> str:
    """The book's switch state, from the same guard read `discovery status` uses."""
    pcfg = PicksConfig()
    name = next((n for n, p in pcfg.books.items() if view_book in (p.account, p.subdir)), None)
    if name is None:
        return "unknown"
    try:
        return nightly._guard_step(s, name).split(": ", 1)[-1]
    except Exception as exc:  # a reconcile break or broken chain is the answer, not a crash
        return f"ATTENTION ({lg.inert(str(exc), 200)})"


def write_note(directory: Path, name: str, text: str) -> Path:
    """Write `text` to `directory/name` through a uniquely named temporary file in the same
    folder and an atomic move; the temporary file is removed on any failure."""
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, directory / name)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return directory / name


def weekly_note(
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
) -> Path:
    """Build and write the week's note; print its first lines and where it went."""
    cfg = note.NoteConfig()
    data = gather(settings, clock, cfg)
    text = note.render(data, cfg)
    path = write_note(notes_dir(settings()), f"weekly-note-{data.session}.md", text)
    for line in text.splitlines()[:2]:
        out(line)
    out(f"written to {path}")
    return path
