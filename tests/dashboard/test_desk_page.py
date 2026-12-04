"""Desk page and `picks summary` over a fixture store with stored pick lists."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from dashboard_nav import app_test, nav_calls_fixture  # noqa: F401
from typer.testing import CliRunner

from tradepartner import cli
from tradepartner.calendar import is_session
from tradepartner.config import Settings
from tradepartner.dashboard import desk_data
from tradepartner.picks import record
from tradepartner.picks.rules import PicksConfig, parse_pick_file
from tradepartner.store.schema import init_schema

_APP_PATH = str(
    Path(__file__).resolve().parents[2] / "src" / "tradepartner" / "dashboard" / "app.py"
)
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
EVIL = "<script>alert(1)</script> **bold** [x](http://evil.example) <img src=x onerror=y>"


def _listing(day: str, *rows: str) -> str:
    return f"list_date: {day}\nmodel: m1\nprompt_version: p1\nticker,weight,reason\n" + "\n".join(
        rows
    )


def _bars(
    settings: Settings,
    tickers: list[str],
    *,
    listed: str = "2020-01-01",
    known: datetime = datetime(2020, 1, 1, tzinfo=UTC),
    since: date = date(2020, 1, 1),
) -> None:
    sessions = [date(2026, 11, 6) + timedelta(days=i) for i in range(45)]
    sessions = [d for d in sessions if is_session(d)]
    with duckdb.connect(settings.store.path) as conn:
        init_schema(conn)
        for t in tickers:
            conn.execute(
                "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
                "ingested_at, source, provenance) VALUES (?, ?, 'NYSE', ?, ?, ?, "
                "'x', 'snapshot')",
                [t, t, listed, known, known],
            )
            for i, d in enumerate(d for d in sessions if d >= since):
                at = datetime(d.year, d.month, d.day, 21, 30, tzinfo=UTC)
                px = 50.0 + (i * 0.1 if t == "AAA" else 0.0)
                conn.execute(
                    "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
                    "volume, known_at, ingested_at, source, provenance) "
                    "VALUES (?, ?, ?, ?, ?, ?, 1000000, ?, ?, 'x', 'bar')",
                    [t, d, px, px, px, px, at, at],
                )


@pytest.fixture
def store(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("PICKS_CONTROL_DRAWS", "4")
    monkeypatch.setenv("STORE__PATH", settings.store.path)
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(Path(settings.store.path).parent / "no.env"))
    _bars(settings, ["AAA", "BBB", "CCC", "SPY", "QQQ"])
    return settings


def _lists(settings: Settings, reason: str = "steady") -> None:
    d = Path(settings.store.path).parent / "data" / "picks"
    first = parse_pick_file(_listing("2026-12-04", f'AAA,0.05,"{reason}"', "BBB,0.05,ok"))
    second = parse_pick_file(_listing("2026-12-11", "AAA,0.05,still good", "CCC,0.05,new"))
    record.store_list(d, first, datetime(2026, 12, 4, 22, tzinfo=UTC), 26)
    record.store_list(d, second, datetime(2026, 12, 11, 22, tzinfo=UTC), 26)


def _build(settings: Settings) -> list[desk_data.BookView]:
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        return desk_data.build_desk(conn, settings, NOW)


def _run(monkeypatch: pytest.MonkeyPatch) -> object:
    monkeypatch.setattr("tradepartner.dashboard.header.now", lambda: NOW)
    monkeypatch.setenv("DASHBOARD_TEST_PAGE", "Desk")
    at = app_test(_APP_PATH)
    at.run()
    return at


def test_empty_state_says_so_and_shows_nothing_else(
    store: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = _run(monkeypatch)
    assert not at.exception  # type: ignore[attr-defined]
    texts = [t.value for t in at.get("text")]  # type: ignore[attr-defined]
    assert texts == ["No pick lists yet. Nothing to score until the first list is stored."]
    assert not at.dataframe and not at.get("metric")  # type: ignore[attr-defined]


def test_one_book_with_two_lists(store: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _lists(store)
    views = _build(store)
    [v] = views
    assert v.n_lists == 2 and v.start == date(2026, 12, 7)
    assert v.buys == ("CCC",) and v.sells == ("BBB",)
    assert {h.ticker for h in v.holdings} == {"AAA", "CCC"}
    assert next(h for h in v.holdings if h.ticker == "AAA").reason == "still good"
    assert [b.name for b in v.benchmarks] == ["SPY", "QQQ"]
    assert v.draws == 4 and v.beats is not None
    assert set(v.chart) == {"daily", "SPY", "QQQ"}
    assert v.sources[0].source == "prices_daily"
    at = _run(monkeypatch)
    assert not at.exception  # type: ignore[attr-defined]
    text = "\n".join(t.value for t in at.get("text"))  # type: ignore[attr-defined]
    assert "daily:" in text and "vs SPY" in text and "2 lists" in text
    assert "Buys: CCC" in text and "Sells: BBB" in text
    assert len(at.dataframe) == 1  # type: ignore[attr-defined]
    assert at.get("metric")  # type: ignore[attr-defined]


def test_reason_with_markup_renders_inert(store: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    d = Path(store.store.path).parent / "data" / "picks"
    one = parse_pick_file(_listing("2026-12-04", f'AAA,0.05,"{EVIL.replace(chr(34), "")}"'))
    record.store_list(d, one, datetime(2026, 12, 4, 22, tzinfo=UTC), 26)
    at = _run(monkeypatch)
    assert not at.exception  # type: ignore[attr-defined]
    # stored text only ever reaches st.text / st.dataframe, never a markdown or html element
    for kind in ("markdown", "html", "caption"):
        for el in at.get(kind):  # type: ignore[attr-defined]
            assert "<script>" not in str(el.value) and "onerror" not in str(el.value)
    frames = at.dataframe  # type: ignore[attr-defined]
    assert "<script>" in str(frames[0].value["reason"].tolist())


def test_summary_text(store: Settings) -> None:
    _lists(store)
    app = cli.make_app(settings=lambda: store, clock=lambda: NOW)
    out = CliRunner().invoke(app, ["picks", "summary"])
    assert out.exit_code == 0, out.output
    first = out.output.splitlines()[0]
    assert first.startswith("daily: ") and "vs SPY" in first and "since 2026-12-07" in first
    assert "2 lists" in first and "of 4 random lists" in first
    assert "Beta" in out.output and "Turnover" in out.output
    none = CliRunner().invoke(app, ["picks", "summary", "--book", "other"])
    assert none.output.strip() == "No pick lists yet."


def test_summary_with_no_lists(store: Settings) -> None:
    app = cli.make_app(settings=lambda: store, clock=lambda: NOW)
    assert CliRunner().invoke(app, ["picks", "summary"]).output.strip() == "No pick lists yet."


PENDING = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)  # the entry session, before any close


def _pending(
    settings: Settings, books: list[str] | None = None, now: datetime = PENDING
) -> tuple[list[tuple[str, date]], list[str]]:
    d = Path(settings.store.path).parent / "data" / "picks"
    base = PicksConfig()
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        scored = [v.book_id for v in desk_data.build_desk(conn, settings, now)]
        return desk_data.pending_books(conn, d, base.book_id, scored, now, books)


def _one_pending_list(store: Settings) -> None:
    d = Path(store.store.path).parent / "data" / "picks"
    one = parse_pick_file(_listing("2026-12-15", "AAA,0.05,only"))
    record.store_list(d, one, datetime(2026, 12, 15, 22, tzinfo=UTC), 26)


def test_book_with_a_list_but_no_close_since_entry_says_so(store: Settings) -> None:
    _one_pending_list(store)
    pending, without = _pending(store, ["daily"])
    assert (pending, without) == ([("daily", date(2026, 12, 15))], [])
    assert desk_data.states([], pending) == [
        "Book daily: list 2026-12-15 started; no close since entry yet"
    ]
    app = cli.make_app(settings=lambda: store, clock=lambda: PENDING)
    out = CliRunner().invoke(app, ["picks", "summary"])
    assert out.exit_code == 0, out.output
    assert out.output.strip() == "Book daily: list 2026-12-15 started; no close since entry yet"
    later = datetime(2026, 12, 16, 22, 0, tzinfo=UTC)  # the entry session has closed
    assert _pending(store, ["daily"], later) == ([], [])


def test_desk_page_names_a_pending_book(store: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _one_pending_list(store)
    monkeypatch.setattr("tradepartner.dashboard.header.now", lambda: PENDING)
    monkeypatch.setenv("DASHBOARD_TEST_PAGE", "Desk")
    at = app_test(_APP_PATH)
    at.run()
    assert not at.exception  # type: ignore[attr-defined]
    texts = [t.value for t in at.get("text")]  # type: ignore[attr-defined]
    assert texts == ["Book daily: list 2026-12-15 started; no close since entry yet"]


def test_an_entered_list_still_scores_and_is_not_pending(store: Settings) -> None:
    _lists(store)  # Dec 4 and Dec 11, both entered and with closes by NOW
    assert _pending(store, ["daily"], NOW) == ([], [])
    assert [v.book_id for v in _build(store)] == ["daily"]


def test_summary_says_a_book_without_lists_has_none(store: Settings) -> None:
    app = cli.make_app(settings=lambda: store, clock=lambda: PENDING)
    assert CliRunner().invoke(app, ["picks", "summary"]).output.strip() == "No pick lists yet."


def _fast(settings: Settings, *rows: tuple[str, str]) -> None:
    """Daily lists in the `fast` book's own folder: (list date, rows)."""
    d = Path(settings.store.path).parent / "data" / "picks" / "fast"
    for day, text in rows:
        lst = parse_pick_file(_listing(day, *text.split(";")))
        at = datetime.fromisoformat(day).replace(hour=22, tzinfo=UTC)
        record.store_list(d, lst, at, 130, weekly=False)


def _spy(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    seen: list[object] = []
    real = desk_data.prepare_scoring

    def wrapped(*a: object, **k: object) -> object:
        out = real(*a, **k)  # type: ignore[arg-type]
        seen.append(out)
        return out

    monkeypatch.setattr(desk_data, "prepare_scoring", wrapped)
    return seen


def test_fast_book_follows_its_own_rules(store: Settings) -> None:
    """Hold limit, cost and the book's profile come from the book, as `picks report` has them."""
    days = ("2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11")
    _fast(
        store,
        *[(d, "AAA,0.05,keep;BBB,0.05,x") for d in days[:-1]],
        (days[-1], "AAA,0.05,keep;BBB,0.05,x;CCC,0.05,new"),
    )
    # AAA and BBB sit in six lists: past 5 sessions they are closed, CCC is the only holding
    d = Path(store.store.path).parent / "data" / "picks" / "fast"
    assert len(record.stored_lists(d)) == 6
    [v] = [x for x in _build(store) if x.book_id == "fast"]
    assert {h.ticker for h in v.holdings} == {"CCC"}
    from tradepartner.picks.rules import PicksConfig
    from tradepartner.picks.score import simulate

    cfg = PicksConfig().select("fast")
    assert cfg.book_cost_bp == 15.0
    with duckdb.connect(store.store.path, read_only=True) as conn:
        sc = desk_data.prepare_scoring(conn, cfg, record.stored_lists(d), NOW)
    final = list(simulate(sc.plan, sc.market, sc.days, cfg.start_cash, 15.0).equity.values())[-1]
    assert v.book.ret == pytest.approx(final / cfg.start_cash - 1)
    assert "AAA" not in sc.plan[-1].weights  # the hold limit closes it in the plan itself


def test_random_control_uses_each_lists_own_time(
    store: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A security that first appears after a list was recorded is never in that list's draw."""
    _bars(
        store,
        ["LATE"],
        known=datetime(2026, 12, 15, 12, tzinfo=UTC),
    )
    _lists(store)
    seen = _spy(monkeypatch)
    _build(store)
    [sc] = seen
    drawn = {t for path in sc.paths for rb in path for t in rb.weights}  # type: ignore[attr-defined]
    assert drawn and "LATE" not in drawn


def test_shorts_without_a_borrow_snapshot_skip_the_control(store: Settings) -> None:
    _fast(store, ("2026-12-04", "AAA,-0.05,short;BBB,0.05,long"))
    [v] = [x for x in _build(store) if x.book_id == "fast"]
    assert v.draws == 0 and v.beats is None


def test_a_name_listed_after_the_first_session_is_priced(
    store: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bars(
        store,
        ["LATE"],
        listed="2026-12-09",
        known=datetime(2026, 12, 9, 12, tzinfo=UTC),
        since=date(2026, 12, 9),
    )
    d = Path(store.store.path).parent / "data" / "picks"
    one = parse_pick_file(_listing("2026-12-04", "AAA,0.05,a"))
    two = parse_pick_file(_listing("2026-12-11", "LATE,0.05,new issue"))
    record.store_list(d, one, datetime(2026, 12, 4, 22, tzinfo=UTC), 26)
    record.store_list(d, two, datetime(2026, 12, 11, 22, tzinfo=UTC), 26)
    seen = _spy(monkeypatch)
    _build(store)
    assert "LATE" in seen[0].market.closes  # type: ignore[attr-defined]


def test_a_pending_list_does_not_change_the_weights_held(store: Settings) -> None:
    _lists(store)
    d = Path(store.store.path).parent / "data" / "picks"
    third = parse_pick_file(_listing("2026-12-15", "AAA,0.05,only"))
    record.store_list(d, third, datetime(2026, 12, 15, 22, tzinfo=UTC), 26)
    [v] = _build(store)
    assert {h.ticker: h.weight for h in v.holdings} == {"AAA": 0.05, "CCC": 0.05}


def test_fresh_bars_show_within_the_hour(store: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """The read time is the cutoff, not the hour it falls in: a 21:30 bar shows at 21:45."""
    _lists(store)
    late = datetime(2026, 12, 16, 21, 45, tzinfo=UTC)
    monkeypatch.setattr("tradepartner.dashboard.header.now", lambda: late)
    monkeypatch.setenv("DASHBOARD_TEST_PAGE", "Desk")
    at = app_test(_APP_PATH)
    at.run()
    text = "\n".join(t.value for t in at.get("text"))  # type: ignore[attr-defined]
    assert "prices_daily: 2026-12-16 21:30 UTC" in text


def test_an_unknown_folder_is_not_scored_as_another_book(store: Settings) -> None:
    _lists(store)
    stray = Path(store.store.path).parent / "data" / "picks" / "stray"
    record.store_list(
        stray,
        parse_pick_file(_listing("2026-12-04", "BBB,0.05,x")),
        datetime(2026, 12, 4, 22, tzinfo=UTC),
        26,
    )
    assert [v.book_id for v in _build(store)] == ["daily"]
