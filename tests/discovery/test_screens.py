"""Screens (#3784 PR 3): a screen on date D is the explore event set on D, reads no outcome
and nothing known after D; its list is recorded append-only; the control book and the pack
column read the record."""

from __future__ import annotations

import ast
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

from tradepartner.calendar import all_sessions, session_close
from tradepartner.cli import make_app
from tradepartner.config import RiskConfig, Settings
from tradepartner.discovery import commands as discovery_commands
from tradepartner.discovery import screens
from tradepartner.explore.engine import run_question
from tradepartner.explore.spec import parse_question
from tradepartner.picks import pack_cmd, reconcile, record
from tradepartner.picks.rules import PicksConfig, parse_pick_file
from tradepartner.store import schema
from tradepartner.store.db import configure_connection

S = [d for d in all_sessions() if d >= date(2019, 1, 2)][:120]
NOW = session_close(S[119])
KNOWN = datetime(2019, 1, 1, tzinfo=UTC)
# A and D fall below their 5-bar mean on sessions 50..53 (D trades more); C is delisted and
# falls on 60..63; B never moves
CLOSES = {
    "SEC_SPY": [100.0 + 0.1 * i for i in range(120)],
    "SEC_A": [10.0] * 50 + [8.0] * 4 + [12.0] * 66,
    "SEC_B": [10.0] * 120,
    "SEC_C": ([10.0] * 60 + [8.0] * 6)[:66],
    "SEC_D": [10.0] * 50 + [8.0] * 4 + [12.0] * 66,
}
VOLUME = {"SEC_A": 1_000_000, "SEC_D": 2_000_000}


def _populate(conn: duckdb.DuckDBPyConnection) -> None:
    for sid, closes in CLOSES.items():
        conn.execute(
            "INSERT INTO securities VALUES (?,?,?,?,?,?,?,?,FALSE)",
            [sid, "CIK" + sid, sid, sid == "SEC_SPY", KNOWN, KNOWN, "config", "snapshot_static"],
        )
        conn.execute(
            "INSERT INTO listings VALUES (?,?,?,?,?,?,?,?,?,FALSE)",
            [sid, sid[4:], "NYSE", "x", S[0], KNOWN, KNOWN, "config", "snapshot_static"],
        )
        conn.execute(
            "INSERT INTO classifications VALUES (?,?,?,?,?,?,?,?,?)",
            [sid, 7372, "common", "common_default", KNOWN, KNOWN, "edgar", "filing", None],
        )
        for i, px in enumerate(closes):
            at = session_close(S[i])
            conn.execute(
                "INSERT INTO prices_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [sid, S[i], px, px, px, px, VOLUME.get(sid, 1_000_000), at, at, "alpaca", "bar"],
            )


def _store() -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn)
    return conn


@pytest.fixture
def store() -> duckdb.DuckDBPyConnection:
    return _store()


SETTINGS = Settings(_env_file=None, store={"path": "data/x.duckdb"})
BODY = """
[screen]
id = "below-5"
top_n = 1
[screen.rank]
by = "dollar_volume"
order = "highest"

[[event]]
condition = "price_vs_sma"
n = 5
side = "below"

[comparison]
kind = "all_other"

[outcome]
horizons = [5]
"""


def spec(extra: str = "", body: str = BODY) -> screens.ScreenSpec:
    return screens.parse_screen((f'name = "t"\n{extra}\n{body}').encode())


def tickers(found: list[screens.Candidate]) -> list[str]:
    return [c.ticker for c in found]


def at(day: date) -> datetime:
    return session_close(day)


def test_screen_on_a_date_is_the_explore_event_set_on_that_date(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """Counts agree with `run_question` for every date, and the names are the hand-computed
    ones (the explore count on D is its count ending D minus its count ending the day before)."""
    sp = spec()

    def explore_events(end: date) -> int:
        # the same file, read as an explore question (it ignores [screen]), ended on `end`
        q = parse_question(f'name = "t"\n{BODY}\n[universe]\nend = {end.isoformat()}\n')
        return run_question(store, SETTINGS, q, NOW).rows[0].events

    for i in (49, 50, 51, 52, 53, 54, 60, 63, 64):
        found = screens.evaluate(store, SETTINGS, sp, S[i], at(S[i]))
        assert len(found) == explore_events(S[i]) - explore_events(S[i - 1]), i
    assert tickers(screens.evaluate(store, SETTINGS, sp, S[50], at(S[50]))) == ["D", "A"]
    assert tickers(screens.evaluate(store, SETTINGS, sp, S[60], at(S[60]))) == ["C"]
    assert screens.evaluate(store, SETTINGS, sp, S[10], at(S[10])) == []


def test_rank_orders_candidates_and_breaks_ties_by_security_id(
    store: duckdb.DuckDBPyConnection,
) -> None:
    hi = screens.evaluate(store, SETTINGS, spec(), S[50], at(S[50]))
    assert [(c.ticker, c.position) for c in hi] == [("D", 1), ("A", 2)]
    lo = spec(body=BODY.replace('"highest"', '"lowest"'))
    assert tickers(screens.evaluate(store, SETTINGS, lo, S[50], at(S[50]))) == ["A", "D"]
    tie = spec(body=BODY.replace('by = "dollar_volume"', 'by = "return"\nn = 1'))
    got = screens.evaluate(store, SETTINGS, tie, S[50], at(S[50]))
    assert tickers(got) == ["A", "D"]  # equal returns: the lower security id first
    assert got[0].rank_value == pytest.approx(-0.2)


def test_top_liquidity_universe_ranks_all_eligible_names_before_event_hits(
    store: duckdb.DuckDBPyConnection,
) -> None:
    store.execute("UPDATE prices_daily SET volume = 100000 WHERE security_id = 'SEC_C'")
    store.execute("UPDATE prices_daily SET volume = 1200000 WHERE security_id = 'SEC_B'")
    two = spec(extra="[universe]\ncommon_only = true\ntop_n_by_liquidity = 2\n")
    three = spec(extra="[universe]\ncommon_only = true\ntop_n_by_liquidity = 3\n")
    # On S50, D is the most liquid, B is second but has no event, and A is third.
    assert tickers(screens.evaluate(store, SETTINGS, two, S[50], at(S[50]))) == ["D"]
    assert tickers(screens.evaluate(store, SETTINGS, three, S[50], at(S[50]))) == ["D", "A"]


def test_data_known_after_the_date_changes_nothing() -> None:
    k = 52
    full, cut = _store(), _store()
    cut.execute("DELETE FROM prices_daily WHERE session > ?", [S[k]])
    # later bars of the full store go wild: volume collapses, prices jump, and a later
    # revision of an old bar is stamped after the date
    full.execute("UPDATE prices_daily SET volume = 1 WHERE session > ?", [S[k]])
    full.execute(
        "UPDATE prices_daily SET close = 99 WHERE session > ? AND security_id = 'SEC_B'", [S[k]]
    )
    late = datetime(2019, 12, 1, tzinfo=UTC)
    full.execute(
        "INSERT INTO prices_daily VALUES ('SEC_B',?,1,1,1,1,1,?,?,'alpaca','bar')",
        [S[k], late, late],
    )
    sp = spec()
    a = screens.evaluate(full, SETTINGS, sp, S[k], at(S[k]))
    b = screens.evaluate(cut, SETTINGS, sp, S[k], at(S[k]))
    assert a == b and tickers(a) == ["D", "A"]


def test_a_screen_builds_no_outcome(
    store: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.explore import engine

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("an outcome was built")

    monkeypatch.setattr(engine, "_outcome", boom)
    assert screens.evaluate(store, SETTINGS, spec(), S[50], at(S[50]))
    src = Path(screens.__file__).read_text()
    names = {n.id for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Name)}
    assert "_outcome" not in names and "run_question" not in names


def test_a_day_that_is_not_a_closed_session_is_refused(store: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(screens.ScreenError, match="not a trading session"):
        screens.evaluate(store, SETTINGS, spec(), date(2019, 1, 5), NOW)
    with pytest.raises(screens.ScreenError, match="not closed"):
        screens.evaluate(store, SETTINGS, spec(), S[60], at(S[55]))


@pytest.mark.parametrize(
    "bad",
    [
        'name = "t"\n[[event]]\ncondition = "return"\nn = 1\nthreshold = 0\nside = "below"\n',
        BODY.replace("top_n = 1", "top_n = 0"),
        BODY.replace('id = "below-5"', 'id = "a b"'),
        BODY.replace('"highest"', '"best"'),
        BODY.replace('by = "dollar_volume"', 'by = "return"'),  # no n
        BODY.replace('by = "dollar_volume"', 'by = "dollar_volume"\nn = 3'),
        BODY.replace("top_n = 1", "top_n = 1\nextra = 1"),
        BODY + "\n[universe]\nend = 2020-01-01\n",
        BODY + "\n[universe]\nstart = 2020-01-01\n",
    ],
)
def test_bad_screen_files_are_refused(bad: str) -> None:
    text = bad if bad.startswith('name = "t"') else f'name = "t"\n{bad}'
    with pytest.raises(screens.ScreenError):
        screens.parse_screen(text.encode())


def test_the_seed_screen_is_a_labelled_starting_screen() -> None:
    path = Path(__file__).parents[2] / "docs/research/screens/decline-63-seed.toml"
    sp = screens.load_screen(path)
    assert path.read_text().startswith("# STARTING SCREEN, NOT A FINDING.")
    cond = sp.question.event[0]
    assert (cond.name, cond.params["n"], cond.params["threshold"]) == ("return", 63, -0.2)
    u = sp.question.universe
    assert u.min_price == 5 and u.min_median_dollar_volume > 0 and u.common_only
    assert sp.top_n == 20 and len(sp.sha256) == 64


def test_the_seed_screen_is_a_pre_registered_explore_question() -> None:
    """The seed file runs as an explore question too: it carries the registration keys
    `explore run` requires, so the file's own comment is true (#3843)."""
    path = Path(__file__).parents[2] / "docs/research/screens/decline-63-seed.toml"
    q = screens.load_screen(path).question
    q.require_registration()
    assert (q.question_id, q.expected_sign, q.proposer) == (
        "decline-63-seed",
        -1,
        "seed screen (#3801)",
    )


# --- the record ------------------------------------------------------------------------


def _found() -> list[screens.Candidate]:
    return [screens.Candidate("SEC_D", "D", 2e7, 1), screens.Candidate("SEC_A", "A", 1e7, 2)]


NIGHT = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)
FRI = date(2026, 12, 4)


def test_the_record_is_append_only_hash_chained_and_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "discovery" / "screens.jsonl"
    sp = spec()
    assert screens.record_screen(path, sp, FRI, _found(), NIGHT) is True
    assert screens.record_screen(path, sp, FRI, _found(), NIGHT) is False
    rows = screens.recorded(path, FRI)
    assert [r["screen_id"] for r in rows] == ["below-5"] and rows[0]["spec_sha256"] == sp.sha256
    assert len(path.read_text().splitlines()) == 1
    with pytest.raises(record.RecordError, match="records are not edited"):
        screens.record_screen(path, sp, FRI, _found()[:1], NIGHT)  # a rerun that disagrees
    other = spec(extra="# edited")  # same id, new hash, same night
    with pytest.raises(record.RecordError):
        screens.record_screen(path, other, FRI, _found(), NIGHT)
    edited = path.read_text().replace('"D"', '"X"')
    path.write_text(edited)
    with pytest.raises(record.RecordError, match="does not verify"):
        screens.recorded(path, FRI)


def test_only_the_latest_completed_session_is_recorded(tmp_path: Path) -> None:
    path = tmp_path / "screens.jsonl"
    with pytest.raises(record.RecordError, match="latest completed session"):
        screens.record_screen(path, spec(), date(2026, 12, 3), [], NIGHT)  # a recompute
    with pytest.raises(record.RecordError, match="tz-aware"):
        screens.record_screen(path, spec(), FRI, [], datetime(2026, 12, 4, 22, 0))  # noqa: DTZ001
    assert not path.exists()
    assert screens.record_screen(path, spec(), FRI, [], NIGHT)  # an empty night is a record


def test_the_record_sits_beside_the_store(tmp_path: Path) -> None:
    assert screens.screens_path(tmp_path / "data" / "tp.duckdb") == (
        tmp_path / "data" / "discovery" / "screens.jsonl"
    )


# --- the control book ------------------------------------------------------------------


def test_the_control_profile_is_its_own_long_only_book() -> None:
    cfg = PicksConfig()
    c = cfg.books["control"]
    assert (c.account, c.cadence, c.subdir, c.allow_short) == ("control", "daily", "control", False)
    assert len({b.account for b in cfg.books.values()}) == len(cfg.books)


def test_control_list_is_the_top_n_of_the_recorded_rank(tmp_path: Path) -> None:
    path = tmp_path / "screens.jsonl"
    sp = spec()
    cands = [screens.Candidate(f"S{i}", f"T{i}", 100.0 - i, i + 1) for i in range(5)]
    screens.record_screen(path, sp, FRI, cands, NIGHT)
    row = screens.recorded(path, FRI)[0]
    pl_ = screens.control_list(row, PicksConfig().select("control"), RiskConfig())
    assert [p.ticker for p in pl_.picks] == ["T0"]  # top_n = 1
    assert pl_.model == "mechanical" and pl_.list_date == FRI
    assert pl_.picks[0].weight == pytest.approx(0.05)  # 1/1 capped at the book's 5%
    assert "screen below-5 rank 1" in pl_.picks[0].reason and sp.sha256[:12] in pl_.picks[0].reason
    text = screens.pick_file_text(pl_)
    assert parse_pick_file(text).picks[0].ticker == "T0"  # `picks run --file` reads it


def test_avoid_screen_cannot_become_a_long_control_list(tmp_path: Path) -> None:
    from tradepartner.discovery import commands

    sp = spec(extra='expected_sign = "-"\n')
    path = tmp_path / "screens.jsonl"
    cands = [screens.Candidate("SEC_A", "A", 1.0, 1)]
    screens.record_screen(path, sp, FRI, cands, NIGHT)
    row = screens.recorded(path, FRI)[0]
    assert screens.candidates_by_security([row]) == {"SEC_A": ["AVOID below-5"]}
    shown = commands._show(sp, FRI, cands)
    assert "avoid names" in shown and "control book" not in shown
    with pytest.raises(screens.ScreenError, match="avoid list"):
        screens.control_list(row, PicksConfig().select("control"), RiskConfig())


def test_control_list_takes_n_names_at_equal_weight(tmp_path: Path) -> None:
    sp = spec(body=BODY.replace("top_n = 1", "top_n = 3"))
    path = tmp_path / "screens.jsonl"
    cands = [screens.Candidate(f"S{i}", f"T{i}", 5.0 - i, i + 1) for i in range(5)]
    screens.record_screen(path, sp, FRI, cands, NIGHT)
    got = screens.control_list(
        screens.recorded(path, FRI)[0], PicksConfig().select("control"), RiskConfig()
    )
    assert [p.ticker for p in got.picks] == ["T0", "T1", "T2"]
    # 1/3 is over the book's 5% cap, so the cap
    assert [p.weight for p in got.picks] == pytest.approx([0.05, 0.05, 0.05])


def test_control_list_refuses_more_names_than_the_book_holds(tmp_path: Path) -> None:
    sp = spec(body=BODY.replace("top_n = 1", "top_n = 25"))
    path = tmp_path / "screens.jsonl"
    screens.record_screen(path, sp, FRI, [], NIGHT)
    with pytest.raises(screens.ScreenError, match="max_names"):
        screens.control_list(
            screens.recorded(path, FRI)[0], PicksConfig().select("control"), RiskConfig()
        )


def test_the_control_book_never_reads_a_model() -> None:
    src = Path(screens.__file__).read_text()
    imported = {
        a.name.split(".")[0] if isinstance(n, ast.Import) else (n.module or "").split(".")[0]
        for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.Import | ast.ImportFrom)
        for a in (n.names if isinstance(n, ast.Import) else n.names[:1])
    }
    assert not imported & {"anthropic", "openai"}


# --- the CLI and the pack column ---------------------------------------------------------


def test_the_screen_reads_utc_under_a_new_york_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4159: `discovery screen` opens the store itself. A New York-time shell must not move
    its TIMESTAMPTZ reads off UTC: the connection is pinned when `run_screen` opens it."""
    import time

    s = _file_store(tmp_path)
    f = tmp_path / "s.toml"
    f.write_text(f'name = "t"\n{BODY}')
    seen: list[datetime] = []
    real = discovery_commands.read_limit

    def spy(conn: duckdb.DuckDBPyConnection, *args: object, **kwargs: object) -> object:
        seen.append(conn.execute("SELECT max(known_at) FROM prices_daily").fetchone()[0])  # type: ignore[index]
        return real(conn, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(discovery_commands, "read_limit", spy)
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        out = discovery_commands.run_screen(s, lambda: NOW, f, S[50], save=False)
    finally:
        monkeypatch.undo()
        time.tzset()
    assert seen and all(v.utcoffset() == timedelta(0) for v in seen), seen
    assert out.startswith(f"screen below-5 on {S[50]}: ")


def _file_store(tmp_path: Path) -> Settings:
    path = tmp_path / "data" / "tp.duckdb"
    path.parent.mkdir()
    with duckdb.connect(str(path)) as conn:
        configure_connection(conn)
        schema.init_schema(conn)
        _populate(conn)
    return Settings(_env_file=None, store={"path": str(path)})


def test_cli_records_a_screen_and_writes_the_control_list(tmp_path: Path) -> None:
    s = _file_store(tmp_path)
    f = tmp_path / "s.toml"
    f.write_text(f'name = "t"\n{BODY}')
    clock = lambda: NOW  # noqa: E731
    app = make_app(settings=lambda: s, clock=clock)
    runner = CliRunner()
    # the latest completed session is the last fixture bar (no event there): an empty record
    res = runner.invoke(app, ["discovery", "screen", str(f)])
    assert res.exit_code == 0 and "0 candidates" in res.output and "recorded in" in res.output
    again = runner.invoke(app, ["discovery", "screen", str(f)])
    assert "already recorded" in again.output
    prev = runner.invoke(app, ["discovery", "screen", str(f), "--as-of", S[50].isoformat()])
    assert prev.exit_code == 0 and "  1 D" in prev.output and "recorded in" not in prev.output
    assert len(screens.recorded(screens.screens_path(s.store.path), S[119])) == 1
    assert runner.invoke(app, ["discovery", "screen", str(f), "--as-of", "nope"]).exit_code == 2
    ctl = runner.invoke(
        app, ["discovery", "control-list", "below-5", "--out", str(tmp_path / "c.txt")]
    )
    assert ctl.exit_code == 0 and "0 names for" in ctl.output
    assert (tmp_path / "c.txt").read_text().startswith(f"list_date: {S[119]}\nmodel: mechanical")
    miss = runner.invoke(app, ["discovery", "control-list", "ghost"])
    assert miss.exit_code != 0 and "no recorded list" in miss.output


def _pack(settings: Settings, as_of: str) -> tuple[str, str]:
    pack_cmd.pack_picks(
        settings=lambda: settings,
        clock=lambda: datetime(2026, 12, 12, 12, tzinfo=UTC),
        as_of=as_of,
        out=None,
        ticker=None,
        echo=lambda _: None,
        book="slow",
    )
    base = Path(settings.store.path).parent / "data" / "picks"
    return (base / f"pack-{as_of}.csv").read_text(), (base / f"pack-{as_of}.md").read_text()


def test_pack_has_a_candidates_column_from_the_record(settings: Settings) -> None:
    from test_picks import _store_with_bars

    _store_with_bars(settings, ["AAA", "BBB"], days=36)
    path = screens.screens_path(settings.store.path)
    day = date(2026, 12, 10)
    cands = [screens.Candidate("BBB", "BBB", 1.0, 1)]
    screens.record_screen(path, spec(), day, cands, datetime(2026, 12, 10, 22, 0, tzinfo=UTC))
    csv_text, md = _pack(settings, "2026-12-10")
    rows = {ln.split(",")[0]: ln for ln in csv_text.splitlines()}
    header = csv_text.splitlines()[0].split(",")
    assert header[-1] == "candidates"
    assert rows["BBB"].endswith(",below-5") and not rows["AAA"].endswith("below-5")
    assert "below-5: 1 candidates" in md


def test_pack_labels_avoid_names(settings: Settings) -> None:
    from test_picks import _store_with_bars

    _store_with_bars(settings, ["AAA", "BBB"], days=36)
    path = screens.screens_path(settings.store.path)
    day = date(2026, 12, 10)
    screens.record_screen(
        path,
        spec(extra='expected_sign = "-"\n'),
        day,
        [screens.Candidate("BBB", "BBB", 1.0, 1)],
        datetime(2026, 12, 10, 22, 0, tzinfo=UTC),
    )
    csv_text, md = _pack(settings, "2026-12-10")
    assert any(
        line.startswith("BBB,") and line.endswith(",AVOID below-5")
        for line in csv_text.splitlines()
    )
    assert "below-5: 1 AVOID names" in md


def test_pack_says_when_no_list_was_recorded_and_refuses_a_broken_chain(
    settings: Settings,
) -> None:
    from test_picks import _store_with_bars

    from tradepartner.picks.rules import Refused

    _store_with_bars(settings, ["AAA"], days=36)
    _, md = _pack(settings, "2026-12-10")
    assert "no screen list was recorded for 2026-12-10" in md
    path = screens.screens_path(settings.store.path)
    screens.record_screen(
        path, spec(), date(2026, 12, 10), _found(), datetime(2026, 12, 10, 22, 0, tzinfo=UTC)
    )
    path.write_text(path.read_text().replace('"A"', '"Z"'))
    with pytest.raises(Refused, match="screen record is refused"):
        _pack(settings, "2026-12-10")
    assert json.loads(path.read_text().splitlines()[0])["screen_id"] == "below-5"


def test_a_night_whose_bars_have_not_landed_is_not_recorded(tmp_path: Path) -> None:
    s = _file_store(tmp_path)
    with duckdb.connect(s.store.path) as conn:
        conn.execute(
            "DELETE FROM prices_daily WHERE session = ? AND security_id <> 'SEC_B'", [S[119]]
        )
    f = tmp_path / "s.toml"
    f.write_text(f'name = "t"\n{BODY}')
    app = make_app(settings=lambda: s, clock=lambda: NOW)
    res = CliRunner().invoke(app, ["discovery", "screen", str(f)])
    assert res.exit_code != 0 and "have not landed" in res.output
    assert not screens.screens_path(s.store.path).exists()


def test_a_preview_stops_at_the_read_limit_but_the_forward_night_does_not(tmp_path: Path) -> None:
    s = _file_store(tmp_path)
    with duckdb.connect(s.store.path) as conn:
        conn.execute(
            "INSERT INTO hypotheses VALUES (1,'h','momentum','t','d','x','{}','y',?,?,?,?,'t')",
            [S[0], S[60], date(2030, 1, 1), KNOWN],
        )
    f = tmp_path / "s.toml"
    f.write_text(f'name = "t"\n{BODY}')
    app = make_app(settings=lambda: s, clock=lambda: NOW)
    runner = CliRunner()
    ok = runner.invoke(app, ["discovery", "screen", str(f), "--as-of", S[50].isoformat()])
    assert ok.exit_code == 0
    late = runner.invoke(app, ["discovery", "screen", str(f), "--as-of", S[70].isoformat()])
    assert late.exit_code != 0 and "holdout start" in late.output
    assert runner.invoke(app, ["discovery", "screen", str(f)]).exit_code == 0


def test_the_control_book_runs_only_the_control_list_output(
    settings: Settings, tmp_path: Path
) -> None:
    from test_picks import NOW as PNOW
    from test_picks import OK, _app, _store_with_bars, listing

    from tradepartner.adapters.fake_broker import FakeBroker

    _store_with_bars(settings, ["AAA", "BBB"], days=29)
    sp = spec()
    screens.record_screen(
        screens.screens_path(settings.store.path),
        sp,
        FRI,
        [screens.Candidate("AAA", "AAA", 1.0, 1)],
        PNOW,
    )
    broker = FakeBroker(
        clock=lambda: PNOW, price_of=lambda s: 50.0, auto_fill=False, paper=True,
        assets={"AAA": OK, "BBB": OK},
    )  # fmt: skip
    app = _app(settings, broker, [], PNOW)
    good = tmp_path / "good.txt"
    out = CliRunner().invoke(app, ["discovery", "control-list", "below-5", "--out", str(good)])
    assert out.exit_code == 0, out.output
    run = ["picks", "run", "--book", "control", "--file"]
    ok = CliRunner().invoke(app, [*run, str(good)])
    assert ok.exit_code == 0 and "would buy AAA" in ok.output, ok.output
    # a hand-written list, a forged marker with another name, and an edited weight are refused
    bad = tmp_path / "bad.txt"
    bad.write_text(listing("BBB,0.05,mine"))
    forged = good.read_text().replace("AAA,", "BBB,")
    other = tmp_path / "forged.txt"
    other.write_text(forged)
    unrecorded = tmp_path / "unrecorded.txt"
    unrecorded.write_text(good.read_text().replace("below-5", "ghost"))
    for f in (bad, other, unrecorded):
        res = CliRunner().invoke(app, [*run, str(f)])
        assert res.exit_code != 0 and "bad pick file" in res.output, (f.name, res.output)


def test_a_verified_empty_control_list_sells_the_holdings(
    settings: Settings, tmp_path: Path
) -> None:
    """A no-hit night is a real list: the control book closes what it holds and saves it."""
    from test_picks import NOW as PNOW
    from test_picks import OK, _app, _store_with_bars

    from tradepartner.adapters.broker import OrderRequest, Side
    from tradepartner.adapters.fake_broker import FakeBroker
    from tradepartner.picks.commands import picks_dir

    _store_with_bars(settings, ["AAA"], days=29)
    screens.record_screen(screens.screens_path(settings.store.path), spec(), FRI, [], PNOW)
    broker = FakeBroker(
        clock=lambda: PNOW, price_of=lambda s: 50.0, auto_fill=True, paper=True,
        assets={"AAA": OK},
    )  # fmt: skip
    seed = OrderRequest("seed-1", "AAA", Side.BUY, quantity=10.0)
    directory = picks_dir(settings, PicksConfig().select("control"))
    reconcile.note_sent(directory, "control", seed, PNOW)
    broker.submit(seed)
    record.note_opened(directory, "control", "AAA", PNOW)
    assert "AAA" in broker.positions()
    app = _app(settings, broker, [], PNOW)
    good = tmp_path / "empty.txt"
    out = CliRunner().invoke(app, ["discovery", "control-list", "below-5", "--out", str(good)])
    assert out.exit_code == 0, out.output
    run = ["picks", "run", "--book", "control", "--file", str(good)]
    res = CliRunner().invoke(app, [*run, "--no-dry-run"])
    assert res.exit_code == 0, res.output
    assert "AAA" not in broker.positions()
    assert record.stored_lists(directory)[-1].picks == ()


def test_an_empty_list_from_a_person_is_still_refused(settings: Settings, tmp_path: Path) -> None:
    from test_picks import NOW as PNOW
    from test_picks import OK, _app, _store_with_bars

    from tradepartner.adapters.fake_broker import FakeBroker

    _store_with_bars(settings, ["AAA"], days=29)
    broker = FakeBroker(clock=lambda: PNOW, price_of=lambda s: 50.0, paper=True, assets={"AAA": OK})
    app = _app(settings, broker, [], PNOW)
    f = tmp_path / "e.txt"
    f.write_text("list_date: 2026-12-04\nmodel: m1\nprompt_version: p1\nticker,weight,reason\n")
    res = CliRunner().invoke(app, ["picks", "run", "--book", "slow", "--file", str(f)])
    assert res.exit_code != 0 and "empty list" in res.output


def test_a_gap_longer_than_the_margin_does_not_drop_a_name(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """A name back from a long halt has its own 6 bars inside the window; sessions are not bars."""
    sp = spec()
    # SEC_B trades on the first 30 sessions and the last 8 (an 82-session halt between): 38
    # bars in all, but only 8 inside the sessions the screen's window spans
    keep = set(S[:30]) | set(S[-8:])
    drops = [d for d in S if d not in keep]
    store.execute(
        "DELETE FROM prices_daily WHERE security_id = 'SEC_B' AND session = ANY(?)", [drops]
    )
    # price falls below its 5-bar mean on the 7th bar of the return
    store.execute(
        "UPDATE prices_daily SET close = 5, open = 5, high = 5, low = 5 "
        "WHERE security_id = 'SEC_B' AND session = ?",
        [S[-1]],
    )
    found = screens.evaluate(store, SETTINGS, sp, S[119], at(S[119]))
    assert "B" in tickers(found)


def test_concurrent_record_screen_appends_keep_one_chain(tmp_path: Path) -> None:
    import threading

    path = tmp_path / "screens.jsonl"
    errors: list[BaseException] = []

    def go(n: int) -> None:
        try:
            screens.record_screen(path, spec(body=BODY.replace("below-5", f"s{n}")), FRI, [], NIGHT)
        except BaseException as exc:
            errors.append(exc)

    ts = [threading.Thread(target=go, args=(n,)) for n in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors
    assert len(screens.recorded(path, FRI)) == 8


def test_weights_round_down_and_verify_the_same_way() -> None:
    risk = RiskConfig(max_position_weight=0.0123457)
    cfg = PicksConfig().select("control")
    row = {
        "screen_id": "s", "spec_sha256": "ab" * 32, "list_date": "2026-12-04",
        "spec": {"top_n": 1, "rank": {"by": "dollar_volume", "order": "highest", "n": None}},
        "candidates": [["AAA", "AAA", 1.0, 1]],
    }  # fmt: skip
    from tradepartner.picks.rules import weight_cap

    picks = screens.control_list(row, cfg, risk)
    text = screens.pick_file_text(picks)
    written = float(text.splitlines()[-1].split(",")[1])
    assert written <= weight_cap(cfg, risk)
    assert written == 0.012345


def test_no_bars_on_the_night_is_refused_even_without_a_baseline(tmp_path: Path) -> None:
    s = _file_store(tmp_path)
    with duckdb.connect(s.store.path) as conn:
        conn.execute("DELETE FROM prices_daily WHERE session >= ?", [S[118]])
    f = tmp_path / "s.toml"
    f.write_text(f'name = "t"\n{BODY}')
    app = make_app(settings=lambda: s, clock=lambda: NOW)
    res = CliRunner().invoke(app, ["discovery", "screen", str(f)])
    assert res.exit_code != 0 and "have not landed" in res.output
    assert not screens.screens_path(s.store.path).exists()


def test_revised_and_zero_volume_rows_do_not_shorten_the_lookback(
    store: duckdb.DuckDBPyConnection,
) -> None:
    sp = spec()
    day = S[119]
    before = screens._lookback_start(store, sp, day, at(day))
    # a re-fetch doubles the rows of every recent session, and one session has no volume
    store.execute(
        "INSERT INTO prices_daily SELECT security_id, session, open, high, low, close, volume, "
        "known_at + INTERVAL 1 HOUR, ingested_at + INTERVAL 1 HOUR, source, provenance "
        "FROM prices_daily WHERE session >= ?",
        [S[60]],
    )
    assert screens._lookback_start(store, sp, day, at(day)) == before


def test_a_revision_to_zero_volume_drops_the_session_from_the_lookback(
    store: duckdb.DuckDBPyConnection,
) -> None:
    sp = spec()
    day = S[119]
    before = screens._lookback_start(store, sp, day, at(day))
    # every name's latest revision of S[100] has no volume: the panel read drops that session
    store.execute(
        "INSERT INTO prices_daily SELECT security_id, session, open, high, low, close, 0, "
        "known_at + INTERVAL 1 HOUR, ingested_at + INTERVAL 1 HOUR, source, provenance "
        "FROM prices_daily WHERE session = ?",
        [S[100]],
    )
    after = screens._lookback_start(store, sp, day, at(day))
    assert before is not None and after is not None and after < before


CROSSING = """
[screen]
id = "cross"
top_n = 5
lookback_sessions = {lookback}
[screen.rank]
by = "dollar_volume"
order = "highest"

[[event]]
condition = "first_crossing_return"
n = 1
threshold = -0.1
spacing = 60
min_price = 0
min_median_dollar_volume = 0

[comparison]
kind = "all_other"

[outcome]
horizons = [5]
"""


def _names(conn: duckdb.DuckDBPyConnection, day: date, lookback: int) -> list[str]:
    body = CROSSING.format(lookback=lookback)
    return tickers(screens.evaluate(conn, SETTINGS, spec(body=body), day, at(day)))


def test_bounded_crossing_read_widens_until_the_greedy_state_is_synced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # SEC_A crosses at S10, S60 and S110 with spacing 60: the full read accepts S10, drops
    # S60 (50 sessions on) and accepts S110. A window starting after S10 would accept S60
    # and drop S110; the read must widen until it reaches back far enough to agree.
    closes = {"SEC_SPY": [100.0] * 120, "SEC_A": [10.0] * 120}
    for k in (10, 60, 110):
        closes["SEC_A"][k : k + 2] = [8.0, 10.0]
    monkeypatch.setattr(sys.modules[__name__], "CLOSES", closes)
    conn = _store()
    full = _names(conn, S[110], 10**6)
    assert full == ["A"]
    assert _names(conn, S[110], 60) == full  # first window (90 sessions) widens
    assert _names(conn, S[110], 200) == full
    assert _names(conn, S[60], 1) == _names(conn, S[60], 10**6) == []


def test_bounded_crossing_read_is_one_pass_once_a_gap_syncs_the_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # crossings at S10 and S100 are more than the spacing apart: a window holding both
    # (or only the second, with a quiet start) needs no widening
    closes = {"SEC_SPY": [100.0] * 120, "SEC_A": [10.0] * 120}
    for k in (10, 100):
        closes["SEC_A"][k : k + 2] = [8.0, 10.0]
    monkeypatch.setattr(sys.modules[__name__], "CLOSES", closes)
    conn = _store()
    assert _names(conn, S[100], 1) == _names(conn, S[100], 10**6) == ["A"]


def test_bounded_read_counts_a_crossing_hidden_in_the_warm_up_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # n = 10: a name's first 11 rows cannot show a crossing, yet the full read sees S55
    # and so drops S115 (60 on, not past the spacing); a window of 40 + 30 margin starts
    # at S45 and would list S115 unless the warm-up rows count as unseen history.
    closes = {"SEC_SPY": [100.0] * 120, "SEC_A": [10.0] * 120}
    for k in (55, 115):
        closes["SEC_A"][k : k + 5] = [8.0] * 5
    monkeypatch.setattr(sys.modules[__name__], "CLOSES", closes)
    conn = _store()
    body = CROSSING.replace("n = 1\n", "n = 10\n").replace("-0.1", "-0.15")

    def run(lookback: int) -> list[str]:
        sp = spec(body=body.format(lookback=lookback))
        return tickers(screens.evaluate(conn, SETTINGS, sp, S[115], at(S[115])))

    assert run(10**6) == []
    assert run(40) == []


def test_greedy_screen_needs_a_pinned_lookback() -> None:
    body = CROSSING.format(lookback=5).replace("lookback_sessions = 5\n", "")
    with pytest.raises(screens.ScreenError, match="lookback_sessions"):
        spec(body=body)
    with pytest.raises(screens.ScreenError, match="applies only"):
        spec(body=BODY.replace("top_n = 1", "top_n = 1\nlookback_sessions = 9"))


def test_a_chained_successor_is_never_born_inside_the_window(
    store: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.store import asof

    since = date(2018, 1, 1)
    assert asof.securities_first_traded_since(store, since, NOW) >= {"SEC_A", "SEC_B"}
    monkeypatch.setattr(asof, "live_chains", lambda _c, _t: (("SEC_OLD", "SEC_A"),))
    born = asof.securities_first_traded_since(store, since, NOW)
    assert "SEC_A" not in born and "SEC_B" in born
