"""Tests for the data-health page (Phase 2 T21, spec reqs 11 and 12).

Driven headless through `streamlit.testing.v1.AppTest` on the shell over a
temp-file copy of the fixture universe, with the page's clock pinned after
the fixture's last session. `load_health_view` is also exercised directly:
it is the page's only reader and needs no Streamlit.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import fields, is_dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import duckdb
import polars as pl
import pytest
from conftest import load_universe_fixtures
from dashboard_nav import app_test, nav_calls_fixture  # noqa: F401
from streamlit.testing.v1 import AppTest

from tradepartner import health
from tradepartner.calendar import all_sessions, session_close
from tradepartner.config import Settings
from tradepartner.dashboard import app, health_page, theme
from tradepartner.health import (
    COVERAGE_REFERENCE_NAMES,
    INDEX_MEMBERS_MISSING,
    INTEGRITY_RULES,
    IndexMembersCheck,
    coverage,
    health_report,
)
from tradepartner.ingest import SOURCES
from tradepartner.store import schema
from tradepartner.store.db import configure_connection, insert_row

ROOT = Path(__file__).resolve().parents[2]
_APP_PATH = str(ROOT / "src" / "tradepartner" / "dashboard" / "app.py")
_PAGE_PY = ROOT / "src" / "tradepartner" / "dashboard" / "health_page.py"
_CONFIG_TOML = ROOT / ".streamlit" / "config.toml"
UNIVERSE_DIR = ROOT / "tests" / "fixtures" / "universe"

LAST = date(2020, 6, 30)
#: After the fixture's last session: every fixture row is known.
T = session_close(LAST) + timedelta(hours=3)
FINISHED = datetime(2020, 6, 30, 23, 0, tzinfo=UTC)
WINDOW = (date(2020, 6, 1), LAST)


def _settings(path: Path) -> Settings:
    return Settings(_env_file=None, store={"path": str(path)})


@pytest.fixture
def store_path(tmp_path: Path) -> Path:
    path = tmp_path / "store.duckdb"
    conn = duckdb.connect(str(path))
    try:
        configure_connection(conn)
        schema.init_schema(conn)
        load_universe_fixtures(conn, UNIVERSE_DIR)
        insert_row(
            conn,
            "ingestion_runs",
            {
                "run_id": 1,
                "started_at": FINISHED - timedelta(minutes=5),
                "finished_at": FINISHED,
                "status": "ok",
                "source": SOURCES[0],
                "mode": "session",
                "rows_added": 3,
                "chunk_cursor": "2020-06-30",
                "message": "fixture run",
            },
        )
        # The stored rates rows need a fresh ok FRED run, or the page rightly says
        # "stale: fred never ran ok" (#3553); the stale test below is about the bars.
        insert_row(
            conn,
            "ingestion_runs",
            {
                "run_id": 100,
                "started_at": FINISHED - timedelta(minutes=5),
                "finished_at": FINISHED,
                "status": "ok",
                "source": "fred",
                "mode": "session",
                "rows_added": 0,
                "chunk_cursor": None,
                "message": "fixture run",
            },
        )
    finally:
        conn.close()
    return path


def _app(monkeypatch: pytest.MonkeyPatch, store_path: Path, now: datetime = T) -> AppTest:
    monkeypatch.setenv("STORE__PATH", str(store_path))
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(store_path.parent / "does-not-exist.env"))
    monkeypatch.setattr(health_page, "_now", lambda: now)
    monkeypatch.setenv("DASHBOARD_TEST_PAGE", "Data health")
    at = app_test(_APP_PATH)
    at.run()
    return at


def _text(at: AppTest) -> str:
    parts: list[Any] = [m.value for m in at.markdown]
    parts += [c.value for c in at.caption]
    parts += [t.value for t in at.text]
    parts += [h.value for h in at.subheader]
    parts += [f"{m.label} {m.value}" for m in at.metric]
    parts += [e.value for kind in (at.info, at.warning, at.error, at.success) for e in kind]
    return "\n".join(str(p) for p in parts)


def test_health_render_reuses_view_until_store_or_inputs_change(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    calls = 0
    original = health_page.load_health_view
    current = [T]

    def counted(*args: Any, **kwargs: Any) -> health_page.HealthView:
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(health_page, "load_health_view", counted)
    at = _app(monkeypatch, store_path)
    monkeypatch.setattr(health_page, "_now", lambda: current[0])
    assert not at.exception
    assert calls == 1
    at.run()
    assert not at.exception
    assert calls == 1

    stat = store_path.stat()
    os.utime(store_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    at.run()
    assert not at.exception
    assert calls == 2

    current[0] = T + timedelta(minutes=1)
    at.run()
    assert not at.exception
    assert calls == 3

    at.date_input(key="health_window").set_value((date(2020, 6, 2), LAST)).run()
    assert not at.exception
    assert calls == 4


def test_page_shows_filename_listing_block(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    assert "Filing-name listings" in _text(_app(monkeypatch, store_path))


def test_integrity_card_explains_a_listed_duplicate_pending_repair(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    original = health_page.load_health_view

    def with_pending(*args: Any, **kwargs: Any) -> health_page.HealthView:
        view = original(*args, **kwargs)
        report = replace(view.report, duplicate_dividends=SimpleNamespace(pending=(object(),)))
        return replace(view, report=report)

    monkeypatch.setattr(health_page, "load_health_view", with_pending)
    at = _app(monkeypatch, store_path)
    assert not at.exception
    assert (
        "duplicate_dividends: pass (1 pending repair; each payment is still counted twice)"
        in _text(at)
    )


def _connect(store_path: Path) -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(str(store_path), read_only=True)
    configure_connection(conn)
    return conn


# --- load_health_view (pure reader) -----------------------------------------


def test_view_carries_the_health_report(store_path: Path) -> None:
    settings = _settings(store_path)
    with _connect(store_path) as conn:
        view = health_page.load_health_view(conn, T, settings, WINDOW)
        report = health_report(conn, T, settings)
    assert view.report.session == LAST
    assert view.report.coverage == report.coverage
    assert view.report.delisted.count == report.delisted.count
    assert view.threshold == settings.ingest.max_missing_share


def test_short_reads_preserve_the_fixture_view(store_path: Path) -> None:
    settings = _settings(store_path)
    with _connect(store_path) as conn:
        expected = health_page.load_health_view(conn, T, settings, WINDOW)
    actual = health_page.load_health_view(
        cast(duckdb.DuckDBPyConnection, app._ReadSteps(settings)), T, settings, WINDOW
    )

    def same(left: Any, right: Any) -> bool:
        if isinstance(left, pl.DataFrame):
            return left.equals(right)
        if is_dataclass(left):
            return all(same(getattr(left, f.name), getattr(right, f.name)) for f in fields(left))
        if isinstance(left, tuple | list):
            return len(left) == len(right) and all(
                same(a, b) for a, b in zip(left, right, strict=True)
            )
        if isinstance(left, dict):
            return left.keys() == right.keys() and all(same(left[k], right[k]) for k in left)
        return bool(left == right)

    assert same(actual, expected)


def test_short_reads_release_store_before_python_aggregation(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    settings = _settings(store_path)
    original = health._current_from
    reached = False

    def check_released(*args: Any, **kwargs: Any) -> Any:
        nonlocal reached
        reached = True
        writer = duckdb.connect(str(store_path), read_only=False)
        writer.close()
        return original(*args, **kwargs)

    monkeypatch.setattr(health, "_current_from", check_released)
    health_page.load_health_view(
        cast(duckdb.DuckDBPyConnection, app._ReadSteps(settings)), T, settings, WINDOW
    )
    assert reached


def test_series_has_every_session_in_the_window(store_path: Path) -> None:
    with _connect(store_path) as conn:
        view = health_page.load_health_view(conn, T, _settings(store_path), WINDOW)
    expected = [s for s in all_sessions() if WINDOW[0] <= s <= WINDOW[1]]
    assert view.series["session"].to_list() == expected


def test_series_rows_and_missing_share(store_path: Path) -> None:
    settings = _settings(store_path)
    with _connect(store_path) as conn:
        view = health_page.load_health_view(conn, T, settings, WINDOW)
        last = coverage(conn, T, settings)
        rows = conn.execute(
            "SELECT count(*) FROM prices_daily WHERE session = ? AND known_at <= ?", [LAST, T]
        ).fetchone()
    row = view.series.row(-1, named=True)
    assert rows is not None and row["rows"] == rows[0]
    assert row["live"] == len(last.live)
    assert row["missing"] == len(last.missing)
    expected = len(last.missing) / len(last.live) if last.live else 0.0
    assert row["missing_share"] == pytest.approx(expected)


def _write(store_path: Path, sql: str, params: list[Any]) -> None:
    with duckdb.connect(str(store_path)) as conn:
        configure_connection(conn)
        conn.execute(sql, params)


def _rows_on(view: health_page.HealthView, session: date) -> dict[str, Any]:
    [row] = view.series.filter(view.series["session"] == session).to_dicts()
    return row


def test_series_reads_only_bars_known_at_t(store_path: Path) -> None:
    day = date(2020, 6, 29)
    late = T + timedelta(days=1)
    # A revision of an existing bar, first known after T.
    _write(
        store_path,
        """
        INSERT INTO prices_daily
        SELECT security_id, session, open, high, low, close + 1, volume, ?, ?, source, provenance
        FROM prices_daily WHERE session = ? ORDER BY security_id LIMIT 1
        """,
        [late, late, day],
    )
    settings = _settings(store_path)
    with _connect(store_path) as conn:
        at_t = health_page.load_health_view(conn, T, settings, WINDOW)
        after = health_page.load_health_view(conn, late + timedelta(hours=1), settings, WINDOW)
    assert _rows_on(after, day)["rows"] == _rows_on(at_t, day)["rows"] + 1


def test_a_name_delisted_later_is_live_before_its_end(store_path: Path) -> None:
    """SEC_WINDOW_DELIST is delisted at T (last bar 2019-06-24) but was live in June 2019:
    a bar it lacks then is missing."""
    day, window = date(2019, 6, 5), (date(2019, 6, 3), date(2019, 6, 7))
    settings = _settings(store_path)
    with _connect(store_path) as conn:
        before = _rows_on(health_page.load_health_view(conn, T, settings, window), day)
    _write(
        store_path,
        "DELETE FROM prices_daily WHERE security_id = ? AND session = ?",
        ["SEC_WINDOW_DELIST", day],
    )
    with _connect(store_path) as conn:
        after = _rows_on(health_page.load_health_view(conn, T, settings, window), day)
    assert after["live"] == before["live"]
    assert after["missing"] == before["missing"] + 1
    assert after["rows"] == before["rows"] - 1


def test_as_of_last_updated_and_staleness(store_path: Path) -> None:
    with _connect(store_path) as conn:
        fresh = health_page.load_health_view(conn, T, _settings(store_path), WINDOW)
        later = session_close(date(2020, 7, 7)) + timedelta(hours=3)
        stale = health_page.load_health_view(conn, later, _settings(store_path), WINDOW)
        known = conn.execute("SELECT max(known_at) FROM prices_daily").fetchone()
    assert known is not None
    assert fresh.as_of is not None and fresh.as_of >= known[0]
    assert fresh.last_updated == FINISHED
    assert fresh.stale_sessions == 0
    allocation_time = session_close(LAST) + timedelta(hours=1)
    with duckdb.connect(str(store_path)) as conn:
        conn.execute(
            "INSERT INTO spinoff_allocations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ["P", "C", LAST, 0.3, allocation_time, allocation_time, "owner", "owner"],
        )
    with _connect(store_path) as conn:
        after_allocation = health_page.load_health_view(conn, T, _settings(store_path), WINDOW)
    assert after_allocation.as_of == fresh.as_of
    # 2020-07-01, 07-02, 07-06 and 07-07 have no bars (07-03 is a holiday).
    assert stale.stale_sessions == 4


def test_empty_store_view(tmp_path: Path) -> None:
    path = tmp_path / "empty.duckdb"
    conn = duckdb.connect(str(path))
    configure_connection(conn)
    schema.init_schema(conn)
    view = health_page.load_health_view(conn, T, _settings(path), WINDOW)
    conn.close()
    assert view.as_of is None
    assert view.last_updated is None
    assert view.stale_sessions is None
    assert view.series["rows"].sum() == 0


# --- render (headless) -------------------------------------------------------


def test_page_is_the_shells_data_health_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []
    monkeypatch.setattr(health_page, "render", lambda conn: seen.append(conn))
    sentinel, settings = object(), Settings(_env_file=None)
    app._DETAIL_PAGES["Data health"](sentinel, settings)  # type: ignore[arg-type]
    assert seen == [sentinel]


def test_render_shows_every_metric(monkeypatch: pytest.MonkeyPatch, store_path: Path) -> None:
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    for label in (
        "Data health",
        "as of",
        "last updated",
        "Coverage",
        "Interior gaps",
        "Delisted names",
        "Last update",
        "Missing share per session",
        "Bars per session",
        "Integrity checks",
        "Sources",
        "Survivorship gap",
        "Unclassifiable",
        "snapshot_static reliance",
        "Liquidity rule",
        "Fill price",
        "Gap report",
        "Stale listings, out of the gap",
        "Listed with no bars after a Form 25",
    ):
        assert label in text, label
    for rule in INTEGRITY_RULES:
        assert rule in text, rule
    for source in SOURCES:
        assert source in text, source
    settings = _settings(store_path)
    with _connect(store_path) as conn:
        report = health_report(conn, T, settings)
    assert f"Delisted names {report.delisted.count}" in text
    assert f"Unclassifiable: {report.unclassifiable.count}" in text
    assert f"snapshot_static reliance: {report.static_reliance.count}" in text
    frames = {tuple(df.value.columns) for df in at.dataframe}
    assert tuple(report.delisted.frame.columns) in frames
    assert tuple(report.listed_without_bars.frame.columns) in frames
    assert tuple(report.gaps.rows.columns) in frames


def test_render_shows_the_delisting_reasons_card(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    """#3215: the report-only delisting-reasons block (T329) gets its own card."""
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    assert "Delisting reasons" in text
    with _connect(store_path) as conn:
        block = health_report(conn, T, _settings(store_path)).delisting_reasons
    assert block is not None
    for line in block.lines():
        assert line.strip() in text, line
    frames = {tuple(df.value.columns) for df in at.dataframe}
    assert block.unknown.is_empty() or tuple(block.unknown.columns) in frames


def test_delisting_reason_lines_render_as_plain_text(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    """#3656: the block's lines are indented plain text, never markdown."""
    at = _app(monkeypatch, store_path)
    assert not at.exception
    prefix = "delisting reasons:"
    assert any(line.startswith(prefix) for t in at.text for line in str(t.value).splitlines())
    assert not [m.value for m in at.markdown if prefix in str(m.value)]


def test_render_marks_a_stale_store(monkeypatch: pytest.MonkeyPatch, store_path: Path) -> None:
    later = session_close(date(2020, 7, 7)) + timedelta(hours=3)
    at = _app(monkeypatch, store_path, now=later)
    assert not at.exception
    assert "stale: 4 sessions" in _text(at)
    assert "4 sessions behind" in _text(at)
    assert "expected until" not in _text(at)
    assert ":orange-badge[" in _text(at)
    assert "stale:" not in _text(_app(monkeypatch, store_path))


@pytest.mark.parametrize(
    ("mode", "status"),
    [("repair", "repaired"), ("holes", "filled"), ("action_retract", "repaired")],
)
def test_a_maintenance_run_never_becomes_the_latest_run(
    monkeypatch: pytest.MonkeyPatch, store_path: Path, mode: str, status: str
) -> None:
    # #2125: a repair, hole-fill or action-retract row is deliberately never
    # `ok`, and it is not an ingest at all, so `last_ingests` leaves it out
    # (this reverses #833's read: the row is hidden, not shown as a caution).
    # It must not become the source's latest run and hide the fixture's `ok`
    # run, or a failed nightly ingest. Started after the fixture's `ok` run
    # but finished no later than `T`.
    _write(
        store_path,
        """
        INSERT INTO ingestion_runs
        (run_id, started_at, finished_at, status, source, mode, rows_added,
         chunk_cursor, message)
        VALUES (2, ?, ?, ?, ?, ?, 0, NULL, 'fixture run')
        """,
        [FINISHED - timedelta(minutes=2), FINISHED, status, SOURCES[0], mode],
    )
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    assert "latest run: ok" in text
    assert f"latest run: {status}" not in text


def test_render_empty_store_has_no_warning(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "empty.duckdb"
    with duckdb.connect(str(path)) as conn:
        configure_connection(conn)
        schema.init_schema(conn)
    at = _app(monkeypatch, path)
    assert not at.exception
    assert not (at.warning or at.info or at.error)
    assert "never" in _text(at)
    assert "no bars yet" in _text(at)
    assert not at.get("arrow_vega_lite_chart")  # no empty chart frames


def test_a_half_picked_window_keeps_the_rest_of_the_page(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    at = _app(monkeypatch, store_path)
    at.date_input(key="health_window").set_value((date(2020, 6, 1),)).run()
    assert not at.exception
    text = _text(at)
    assert "as of" in text and "Integrity checks" in text
    assert "Pick an end date" in text


def test_cached_page_rerun_opens_only_a_read_only_probe(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    opened: list[object] = []
    real_connect = duckdb.connect

    def _counting_connect(*args: Any, **kwargs: Any) -> duckdb.DuckDBPyConnection:
        opened.append(kwargs.get("read_only"))
        return real_connect(*args, **kwargs)

    at = _app(monkeypatch, store_path)
    monkeypatch.setattr(duckdb, "connect", _counting_connect)
    at.run()
    assert not at.exception
    assert opened == [True]


# --- Statement facts (#660, T77c) -------------------------------------------


def test_statement_card_renders_off_when_switched_off(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    monkeypatch.setenv("EDGAR__STATEMENT_FACTS_ENABLED", "false")  # on by default since T78
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    assert "Statement facts" in text
    assert "Switch (`edgar.statement_facts_enabled`): **off**" in text
    assert "Switch is off: nothing to report." in text


def test_statement_card_shows_the_last_run_counts_and_warns_on_vintage_late(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    _write(
        store_path,
        "UPDATE ingestion_runs SET message = ? WHERE source = 'edgar'",
        ["statement_held: 2, statement_vintage_late: 3, statement_derived: 1"],
    )
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    assert "Last EDGAR run: derived 1, held 2, vintage_late 3" in text
    # `theme.status_badge` renders as a `st.badge` markdown element (#660).
    assert any("statement_vintage_late: 3" in str(m.value) for m in at.markdown)


def test_statement_card_labels_parse_only_counts(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    _write(
        store_path,
        "UPDATE ingestion_runs SET message = ? WHERE source = 'edgar'",
        ["statement_non_usd: 2, statement_malformed: 3, statement_none: 4"],
    )
    at = _app(monkeypatch, store_path)
    assert not at.exception
    label = "non_usd, malformed, none: parsed CIKs only (a cache hit adds zero)"
    assert label in _text(at)


def test_statement_card_leaves_the_other_counts_unlabelled(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    _write(
        store_path,
        "UPDATE ingestion_runs SET message = ? WHERE source = 'edgar'",
        ["statement_conflicts: 1, statement_held: 2, statement_derived: 3"],
    )
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    assert "Last EDGAR run: conflicts 1, derived 3, held 2" in text
    assert "parsed CIKs only" not in text


def test_statement_card_shows_no_warning_when_vintage_late_is_zero(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    _write(
        store_path,
        "UPDATE ingestion_runs SET message = ? WHERE source = 'edgar'",
        ["statement_held: 2, statement_vintage_late: 0"],
    )
    at = _app(monkeypatch, store_path)
    assert not at.exception
    assert not any("statement_vintage_late" in str(m.value) for m in at.markdown)


def test_statement_card_shows_coverage_when_the_switch_is_on(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    monkeypatch.setenv("EDGAR__STATEMENT_FACTS_ENABLED", "true")
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    assert "Switch (`edgar.statement_facts_enabled`): **on**" in text
    assert "Coverage:" in text
    assert "Derived gross profit:" in text
    assert "Switch is off" not in text


# --- theme -------------------------------------------------------------------


# --- the coverage-reference card (#1541, T180) -------------------------------


def test_view_computes_the_coverage_block_only_when_asked(store_path: Path) -> None:
    """A plain view never computes the block, even while `check_enabled` is on."""
    settings = Settings(
        _env_file=None,
        store={"path": str(store_path)},
        coverage={"reference_names": ["CIK0001000019:PRE9"], "check_enabled": True},
    )
    with _connect(store_path) as conn:
        plain = health_page.load_health_view(conn, T, settings, WINDOW)
        asked = health_page.load_health_view(
            conn, T, settings, WINDOW, with_coverage_reference=True
        )
    assert plain.report.coverage_reference is None
    assert asked.report.coverage_reference is not None
    assert asked.report.coverage_reference.failed
    assert health_page.coverage_badge(None) == (
        f"{COVERAGE_REFERENCE_NAMES}: not computed",
        "warning",
    )
    assert health_page.coverage_badge(asked.report.coverage_reference) == (
        f"{COVERAGE_REFERENCE_NAMES}: fail (2)",
        "critical",
    )


def test_render_shows_the_coverage_card_not_computed_until_asked(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the coverage block was computed on a refresh")

    monkeypatch.setattr(health, "_coverage_reference", refuse)
    monkeypatch.setenv("COVERAGE__CHECK_ENABLED", "true")
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    assert "Coverage against the reference list" in text
    assert "Not computed" in text
    assert [b.label for b in at.button] == ["Run coverage check"]


def test_render_computes_the_coverage_card_when_its_button_is_pressed(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    monkeypatch.setenv("COVERAGE__REFERENCE_NAMES", '["CIK0001000019:PRE9"]')
    at = _app(monkeypatch, store_path)
    assert "Not computed" in _text(at)
    at.button(key=health_page.COVERAGE_BUTTON_KEY).click().run()
    assert not at.exception
    text = _text(at)
    assert "Mode: **report-only** (`coverage.check_enabled`)" in text
    assert "Missing reference names (2)" in text
    assert "Late-known listings (1)" in text
    assert "Not computed" not in text


def test_no_colour_literal_in_page_code() -> None:
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", _PAGE_PY.read_text(encoding="utf-8"))


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_config_toml_mirrors_the_theme_tokens(mode: str) -> None:
    config = tomllib.loads(_CONFIG_TOML.read_text(encoding="utf-8"))["theme"][mode]
    assert config == theme.streamlit_theme(theme.PALETTES[mode])


def test_palettes_follow_the_design_standard() -> None:
    light, dark = theme.PALETTES["light"], theme.PALETTES["dark"]
    assert light.background == "#f6f7f4" and dark.background == "#12161a"
    assert light.series == ("#2a78d6", "#eb6834", "#1baf7a", "#eda100")
    assert dark.series == ("#3987e5", "#d95926", "#199e70", "#c98500")
    assert (light.critical, light.critical_bg) == ("#b23f36", "#f7dedb")


def test_rates_card_shows_fixture_and_fred_attribution(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    at = _app(monkeypatch, store_path)
    text = _text(at)
    assert "Rates" in text
    assert "DTB3" in text
    assert "revised keys" in text
    assert (
        "This product uses the FRED® API but is not endorsed or certified "
        "by the Federal Reserve Bank of St. Louis." in text
    )


# --- Borrow status (#1506, T171e) ---------------------------------------------


def test_borrow_card_shows_the_block_and_the_switch_warning(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    """The fixture's borrow rows, the latest observation from the run cursor,
    the shortable and ETB counts at it, the last run's counts, and the
    switch warning as a badge while `borrow.enabled` is off."""
    _write(
        store_path,
        "INSERT INTO ingestion_runs VALUES (?, ?, ?, 'ok', 'alpaca_assets', 'session', 1, ?, ?)",
        [
            "borrow-1",
            FINISHED - timedelta(hours=2),
            FINISHED - timedelta(hours=2),
            "2020-06-30T21:00:00+00:00",
            "borrow_new=0; borrow_changed=1; borrow_vanished=1",
        ],
    )
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    assert "Borrow status" in text
    assert "Switch (`borrow.enabled`): **off**" in text
    assert "11 rows · 6 assets" in text
    assert "Latest observation 2020-06-30 21:00 UTC · latest known at 2020-06-30 21:00 UTC" in text
    assert "At the latest observation: 5 shortable, 4 easy to borrow (active assets)" in text
    assert "Last snapshot run: ok; changed 1, new 0, rows_added 1, vanished 1" in text
    assert any("borrow.enabled is off" in str(m.value) for m in at.markdown)


def test_borrow_card_with_no_observation_and_the_switch_on(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    monkeypatch.setenv("BORROW__ENABLED", "true")
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    assert "Switch (`borrow.enabled`): **on**" in text
    assert "Latest observation never" in text
    assert "At the latest observation" not in text
    assert "Last snapshot run: never; none" in text
    assert any("no borrow snapshot observed" in str(m.value) for m in at.markdown)


# --- the answer-key table (#1682, T189b) ---------------------------------------


def test_the_coverage_card_shows_the_answer_key_table_from_the_report(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    at = _app(monkeypatch, store_path)
    at.button(key=health_page.COVERAGE_BUTTON_KEY).click().run()
    assert not at.exception
    text = _text(at)
    assert "S&P 500 answer key (a check only, never a source)" in text
    assert "Key commit `a2430f2af0c79ddf0748e91de11bdeb1616ab5a7`" in text
    assert "Answer-key misses (" in text
    assert "index_members_missing: " in text


def test_the_index_badge_is_critical_only_when_the_block_fails(store_path: Path) -> None:
    def view(**coverage: Any) -> IndexMembersCheck:
        settings = Settings(_env_file=None, store={"path": str(store_path)}, coverage=coverage)
        with _connect(store_path) as conn:
            block = health_page.load_health_view(
                conn, T, settings, WINDOW, with_coverage_reference=True
            ).report.coverage_reference
        assert block is not None and block.index_members is not None
        return block.index_members

    report_only = view()
    assert health_page.index_badge(report_only)[1] == "warning"
    assert health_page.index_badge(view(index_max_missing=0)) == (
        f"{INDEX_MEMBERS_MISSING}: {report_only.worst} max missing per session: fail (max 0)",
        "critical",
    )
    assert health_page.index_badge(view(index_max_missing=10_000))[1] == "good"


def test_the_not_computed_card_warns_while_the_index_threshold_is_set(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    monkeypatch.setenv("COVERAGE__INDEX_MAX_MISSING", "5")
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    assert "Not computed" in text
    assert f"`health --check` enforces {INDEX_MEMBERS_MISSING}" in text


# --- Mergers (#1762, T248e) ----------------------------------------------------


def test_mergers_card_shows_the_block(monkeypatch: pytest.MonkeyPatch, store_path: Path) -> None:
    """Rows by kind, the latest `known_at`, the last run's counts, and the
    stock merger's acquiree as the one with a bar after its effective date."""
    _write(
        store_path,
        "INSERT INTO ingestion_runs VALUES (?, ?, ?, 'ok', 'alpaca', 'session', 1, ?, ?)",
        [
            "merger-1",
            FINISHED - timedelta(hours=2),
            FINISHED - timedelta(hours=2),
            "2020-06-30",
            "mergers_stored=1; merger_rows_refused=2; actions_unresolved=3; merger_self=0",
        ],
    )
    at = _app(monkeypatch, store_path)
    assert not at.exception
    text = _text(at)
    assert "Mergers" in text
    assert "cash 1 · stock 1 · stock_and_cash 0" in text
    assert "Latest known at 2020-02-18 21:00 UTC" in text
    assert "Last run: merger_self 0, not_yet_known 0, refused 2, stored 1, unresolved 3" in text
    assert "Merger conflicts (0)" in text
    assert "Acquirees with a bar after their effective date (1)" in text
    after = [df.value for df in at.dataframe if "effective_date" in df.value.columns]
    assert [list(f["security_id"]) for f in after] == [["SEC_DIV_CANCELLED"]]


def test_mergers_card_with_no_run_says_never(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    at = _app(monkeypatch, store_path)
    assert not at.exception
    assert "Last run: never" in _text(at)


def test_render_says_the_one_session_gap_is_expected_before_the_ingest(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    before_ingest = session_close(date(2020, 7, 1)) + timedelta(hours=1)
    text = _text(_app(monkeypatch, store_path, now=before_ingest))
    assert "expected until tonight's 18:30 ET ingest" in text
    assert "stale: 1 session (expected until the 18:30 ET ingest)" in text


def test_render_leads_with_a_fine_verdict_on_a_current_store(
    monkeypatch: pytest.MonkeyPatch, store_path: Path
) -> None:
    assert "Data: checks pass" in _text(_app(monkeypatch, store_path))


def test_a_sec_forms_backfill_run_is_not_last_updated(store_path: Path) -> None:
    """#2624: a forms-only backfill's run rows never make the page look updated."""
    later = FINISHED + timedelta(minutes=30)
    for run_id, source in (("2624a", "sec_forms"), ("2624b", "sec_insider_bulk")):
        _write(
            store_path,
            "INSERT INTO ingestion_runs VALUES (?, ?, ?, 'ok', ?, 'backfill', 0, 'x', 'x')",
            [run_id, later, later, source],
        )
    with _connect(store_path) as conn:
        view = health_page.load_health_view(
            conn, later + timedelta(minutes=1), _settings(store_path), WINDOW
        )
    assert view.last_updated == FINISHED


def test_health_cache_key_sees_a_wal_change_and_stays_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A commit sitting in the .wal misses the cache; the cache never outgrows its limit."""
    store = tmp_path / "s.duckdb"
    store.write_bytes(b"x")
    wal = tmp_path / "s.duckdb.wal"
    settings = Settings.model_validate({"store": {"path": str(store)}})
    calls = 0

    def fake(*args: Any, **kwargs: Any) -> object:
        nonlocal calls
        calls += 1
        return object()

    monkeypatch.setattr(health_page, "load_health_view", fake)
    health_page._health_cache.clear()
    conn = cast(duckdb.DuckDBPyConnection, None)
    health_page._cached_health_view(conn, T, settings, None, with_coverage_reference=False)
    health_page._cached_health_view(conn, T, settings, None, with_coverage_reference=False)
    assert calls == 1
    wal.write_bytes(b"w")  # the WAL appears: same main file, new commit
    health_page._cached_health_view(conn, T, settings, None, with_coverage_reference=False)
    assert calls == 2
    for i in range(30):
        health_page._cached_health_view(
            conn, T + timedelta(minutes=i + 1), settings, None, with_coverage_reference=False
        )
    assert len(health_page._health_cache) <= health_page._CACHE_LIMIT
    health_page._health_cache.clear()


# --- Latest-run badge (#4060) -----------------------------------------------


def test_latest_run_badge_treats_a_skip_or_pause_as_a_caution() -> None:
    """#4060: a `skipped` (or paused) run is a caution, never a failure."""
    assert health_page.latest_run_badge(None) == ("never run", "warning")
    assert health_page.latest_run_badge("ok") == ("latest run: ok", "good")
    for status in ("skipped", "paused_disk", "paused_quiet"):
        assert health_page.latest_run_badge(status) == (f"latest run: {status}", "warning")
    for status in ("failed", "partial", "mixed"):
        assert health_page.latest_run_badge(status) == (f"latest run: {status}", "critical")


def test_sources_card_shows_a_skipped_latest_run_as_a_warning(
    store_path: Path,
) -> None:
    """#4060: a `skipped` latest run on the sources card gets the orange badge."""
    later = FINISHED + timedelta(minutes=30)
    _write(
        store_path,
        "INSERT INTO ingestion_runs VALUES (?, ?, ?, 'skipped', ?, 'session', 0, 'x', 'lock held')",
        ["4060skip", later, later, SOURCES[0]],
    )
    with _connect(store_path) as conn:
        view = health_page.load_health_view(
            conn, later + timedelta(minutes=1), _settings(store_path), WINDOW
        )
    [ingest] = [i for i in view.report.ingests if i.source == SOURCES[0]]
    assert ingest.latest_status == "skipped"
    assert health_page.latest_run_badge(ingest.latest_status) == (
        f"latest run: {ingest.latest_status}",
        "warning",
    )


def test_sources_card_keeps_a_failed_latest_run_critical(store_path: Path) -> None:
    """#4060: a failure stays red; only a skip or pause becomes a caution."""
    later = FINISHED + timedelta(minutes=30)
    _write(
        store_path,
        "INSERT INTO ingestion_runs VALUES (?, ?, ?, 'failed', ?, 'session', 0, 'x', 'boom')",
        ["4060fail", later, later, SOURCES[0]],
    )
    with _connect(store_path) as conn:
        view = health_page.load_health_view(
            conn, later + timedelta(minutes=1), _settings(store_path), WINDOW
        )
    [ingest] = [i for i in view.report.ingests if i.source == SOURCES[0]]
    assert ingest.latest_status == "failed"
    assert health_page.latest_run_badge(ingest.latest_status) == (
        f"latest run: {ingest.latest_status}",
        "critical",
    )
