"""Desk page and `picks summary` over a fixture store with stored pick lists."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from dashboard_nav import app_test, nav_calls_fixture  # noqa: F401
from typer.testing import CliRunner

from tradepartner import cli
from tradepartner.config import Settings
from tradepartner.dashboard import desk_data
from tradepartner.picks import record
from tradepartner.picks.rules import parse_pick_file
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


def _bars(settings: Settings, tickers: list[str]) -> None:
    sessions = [date(2026, 11, 6) + timedelta(days=i) for i in range(45)]
    sessions = [d for d in sessions if d.weekday() < 5]
    with duckdb.connect(settings.store.path) as conn:
        init_schema(conn)
        for t in tickers:
            when = datetime(2020, 1, 1, tzinfo=UTC)
            conn.execute(
                "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
                "ingested_at, source, provenance) VALUES (?, ?, 'NYSE', '2020-01-01', ?, ?, "
                "'x', 'snapshot')",
                [t, t, when, when],
            )
            for i, d in enumerate(sessions):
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
    at.run(timeout=60)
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
