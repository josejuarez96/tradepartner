"""Event frames (#3784 PR 8): as-of features, label intervals, fingerprint, safe writes."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import polars as pl
import pytest
from typer.testing import CliRunner

from tradepartner.calendar import all_sessions, session_close
from tradepartner.cli import make_app
from tradepartner.config import Settings
from tradepartner.explore import frame as fm
from tradepartner.explore import stats
from tradepartner.explore.engine import run_question
from tradepartner.explore.spec import QuestionError, parse_question
from tradepartner.store import schema
from tradepartner.store.db import configure_connection

S = [d for d in all_sessions() if d >= date(2019, 1, 2)][:120]
NOW = session_close(S[119])
KNOWN = datetime(2019, 1, 1, tzinfo=UTC)
MIN = timedelta(minutes=1)
SPEC = (
    'name = "Drop frame"\n[[event]]\ncondition = "price_vs_sma"\nn = 5\nside = "below"\n'
    "[outcome]\nhorizons = [5]\n"
)


def _closes() -> dict[str, list[float]]:
    a = [10.0] * 50 + [8.0] * 4 + [12.0] * 66
    c = ([10.0] * 60 + [8.0] * 6)[:66]
    return {
        "SEC_SPY": [100.0 + 0.1 * i for i in range(120)],
        "SEC_A": a,
        "SEC_B": [10.0] * 120,
        "SEC_C": c,
    }


def _form4(
    conn: duckdb.DuckDBPyConnection, acc: str, filer: str, known: datetime, **kw: object
) -> None:
    director, officer, ten = kw.get("roles", (False, False, False))  # type: ignore[misc]
    conn.execute(
        "INSERT INTO sec_form4_transactions VALUES (?, 'CIK_A', ?, ?, ?, ?, ?, FALSE, ?, NULL, "
        "?, 'A', ?, 10, ?, 'D', 'Common', NULL, ?, ?, ?, 'x', 'filing')",
        [
            acc,
            filer,
            kw.get("line", 0),
            director,
            officer,
            ten,
            kw.get("tdate", S[40]),
            kw.get("code", "P"),
            kw.get("shares", 100),
            kw.get("owned", 1000),
            known,
            known,
            known,
        ],
    )


def _populate(conn: duckdb.DuckDBPyConnection, holdout: date | None = None) -> None:
    for sid, cik, bench in (
        ("SEC_SPY", "CIK_SPY", True),
        ("SEC_A", "CIK_A", False),
        ("SEC_B", "CIK_B", False),
        ("SEC_C", "CIK_C", False),
    ):
        conn.execute(
            "INSERT INTO securities VALUES (?,?,?,?,?,?,?,?,FALSE)",
            [sid, cik, sid, bench, KNOWN, KNOWN, "config", "snapshot_static"],
        )
        conn.execute(
            "INSERT INTO listings VALUES (?,?,?,?,?,?,?,?,?,FALSE)",
            [sid, sid[4:], "NYSE", "x", S[0], KNOWN, KNOWN, "config", "snapshot_static"],
        )
        conn.execute(
            "INSERT INTO classifications VALUES (?,?,?,?,?,?,?,?,?)",
            [sid, 7372, "common", "common_default", KNOWN, KNOWN, "edgar", "filing", None],
        )
        for i, px in enumerate(_closes()[sid]):
            at = session_close(S[i])
            conn.execute(
                "INSERT INTO prices_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [sid, S[i], px, px, px, px, 1_000_000, at, at, "alpaca", "bar"],
            )
    # the table's coverage starts well before the panel: one old sale, outside every window
    _form4(
        conn,
        "old-sale",
        "F8",
        session_close(S[0]) - timedelta(days=300),
        code="S",
        tdate=date(2018, 3, 1),
    )
    # Form 4: one director buy before the first event; a second owner (officer) and a joint
    # ten-percent owner of the SAME line known one minute after S[50]'s close
    _form4(conn, "a1", "F1", session_close(S[49]) - 60 * MIN, roles=(True, False, False))
    after = session_close(S[50]) + MIN
    _form4(conn, "a2", "F2", after, roles=(False, True, False), shares=300, owned=600)
    _form4(conn, "a2", "F3", after, roles=(False, False, True), shares=300, owned=600)
    # revenue: this year's quarter is reported one minute after S[50]'s close
    for end, value, known, acc in (
        (date(2018, 3, 31), 100.0, datetime(2018, 5, 1, tzinfo=UTC), "r1"),
        (date(2019, 3, 31), 130.0, after, "r2"),
    ):
        conn.execute(
            "INSERT INTO statement_facts VALUES ('CIK_A', 'revenue', 'Revenues', "
            "?, ?, 90, ?, 'USD', '10-Q', ?, 'reported', FALSE, ?, ?, 'x', 'filing')",
            [end - timedelta(days=89), end, value, acc, known, known],
        )
    if holdout is not None:
        conn.execute(
            "INSERT INTO hypotheses VALUES (1,'h','momentum','t','d','x','{}','y',?,?,?,?,'t')",
            [S[0], holdout, date(2030, 1, 1), KNOWN],
        )


def _settings(path: str = "data/x.duckdb", **explore: object) -> Settings:
    return Settings(
        _env_file=None,
        events={"sec_forms_read_enabled": True},
        store={"path": path},
        explore=explore,
    )


@pytest.fixture
def store() -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn)
    return conn


def _build(store: duckdb.DuckDBPyConnection, spec: str = SPEC, **explore: object) -> fm.Frame:
    return fm.build_frame(store, _settings(**explore), parse_question(spec), NOW)


def test_one_row_per_event_with_the_documented_columns(store: duckdb.DuckDBPyConnection) -> None:
    f = _build(store).frame
    assert f.height == 8  # A: sessions 50..53, C: 60..63
    assert f["event_id"].n_unique() == 8
    for col in (
        "event_id",
        "event_date",
        "event_known_at",
        "era",
        "fingerprint",
        "ins_buy_filers",
        "ins_buy_director",
        "revenue_yoy_q",
        "ret_h5",
        "excess_spy_h5",
        "vol_change_h5",
        "drop_h5",
        "label_start",
        "label_end_h5",
        "indep_h5",
        "block_h5",
    ):
        assert col in f.columns, col


def test_no_feature_is_known_after_its_event_and_labels_start_after_it(
    store: duckdb.DuckDBPyConnection,
) -> None:
    f = _build(store).frame
    ev = f["event_known_at"]
    for col in ("f4_known_at_max", "facts_known_at_max"):
        late = f.filter(pl.col(col).is_not_null() & (pl.col(col) > ev))
        assert late.is_empty(), col
    assert f.filter(pl.col("label_start") <= ev).is_empty()
    labelled = f.filter(pl.col("label_end_h5").is_not_null())
    assert labelled.height > 0
    assert labelled.filter(pl.col("label_end_h5") <= pl.col("label_start")).is_empty()
    # the frame's event close is the session's own close
    a50 = f.filter(pl.col("event_date") == S[50]).row(0, named=True)
    assert a50["event_known_at"] == session_close(S[50])
    assert a50["label_start"] > session_close(S[50])


def test_after_close_filings_and_reports_count_from_the_next_session(
    store: duckdb.DuckDBPyConnection,
) -> None:
    f = _build(store).frame.filter(pl.col("security_id") == "SEC_A").sort("event_date")
    by = {r["event_date"]: r for r in f.iter_rows(named=True)}
    d50, d51 = by[S[50]], by[S[51]]
    # S[50]: only the director's buy, known before the close; the 1-minute-late filing and
    # the late revenue report are invisible
    assert d50["ins_buy_filers"] == 1 and d50["ins_buy_director"] == 1
    assert d50["ins_buy_officer"] == 0 and d50["ins_buy_ten_pct"] == 0
    assert d50["revenue_yoy_q"] is None and d50["facts_known_at_max"] is None
    # S[51]: three owners, the joint line's value counted once (300 sh * 10 + 100 sh * 10)
    assert d51["ins_buy_filers"] == 3 and d51["ins_buy_officer"] == 1
    assert d51["ins_buy_ten_pct"] == 1
    assert d51["ins_buy_value"] == pytest.approx(4000.0)
    assert d51["ins_buy_holdings_ratio"] == pytest.approx(0.5)  # 300 of 600 held after
    assert d51["revenue_yoy_q"] == pytest.approx(0.3)
    assert d51["f4_known_at_max"] == session_close(S[50]) + MIN
    assert d51["ins_sell_filers"] == 0 and d50["ins_buy_days_since"] is not None


def test_price_features_are_hand_computed(store: duckdb.DuckDBPyConnection) -> None:
    f = _build(store).frame
    a50 = f.filter((pl.col("security_id") == "SEC_A") & (pl.col("event_date") == S[50])).row(
        0, named=True
    )
    assert a50["r5"] == pytest.approx(8 / 10 - 1)
    assert a50["spy_r63"] is None  # not enough SPY history in 50 sessions
    assert a50["log_price"] == pytest.approx(2.0794415, abs=1e-6)  # ln 8
    assert a50["security_type"] == "common" and a50["sic2"] == 73


def test_classification_is_as_of_the_event_not_the_read_limit(
    store: duckdb.DuckDBPyConnection,
) -> None:
    store.execute(
        "INSERT INTO classifications VALUES ('SEC_A', 6770, 'etf', 'later', ?, ?, 'edgar', "
        "'filing', NULL)",
        [session_close(S[52]), session_close(S[52])],
    )
    f = _build(store).frame.filter(pl.col("security_id") == "SEC_A")
    types = {r["event_date"]: (r["security_type"], r["sic2"]) for r in f.iter_rows(named=True)}
    assert types[S[51]] == ("common", 73)  # reclassified later: earlier events unchanged
    assert types[S[53]] == ("etf", 67)


def test_outcomes_match_the_event_engine(store: duckdb.DuckDBPyConnection) -> None:
    f = _build(store).frame
    res = run_question(
        store,
        _settings(),
        parse_question(SPEC + "[comparison]\nkind = 'all_other'\n"),
        NOW,
    ).rows[0]
    assert f["ret_h5"].drop_nulls().len() == res.events
    assert f["ret_h5"].mean() == pytest.approx(res.mean_event)
    # C's bars stop after session 65 with no delisting record: last close kept, counted
    assert (f["exit_kind_h5"] == "last_close").sum() == res.stopped_no_record
    a50 = f.filter((pl.col("security_id") == "SEC_A") & (pl.col("event_date") == S[50])).row(
        0, named=True
    )
    assert a50["ret_h5"] == pytest.approx(0.5)  # entry open 8 at S[51], exit close 12 at S[55]
    assert a50["exit_session_h5"] == S[55]
    assert a50["exit_kind_h5"] == "bar"
    assert a50["label_end_h5"] == session_close(S[55])


def test_drop_flag_uses_the_lowest_close_in_the_window() -> None:
    sess = list(range(8))
    bars = pl.DataFrame(
        {
            "security_id": ["x"] * 8,
            "si": sess,
            "open": [10.0, 10.0, 10.0, 10.0, 8.0, 8.0, 8.0, 8.0],
            "close": [10.0, 10.0, 10.0, 7.5, 8.0, 8.0, 8.0, 8.0],
        }
    ).with_columns(pl.col("si").cast(pl.Int32), pl.int_range(0, 8).alias("rid"))
    ev = bars.filter(pl.col("si") == 1).select("rid", "security_id", "si")
    # entry open 10 at si 2; closes 10, 7.5, 8 -> low 7.5 is -25%
    assert fm._drop_flags(ev, bars, 3, 7, 0.20)["drop"].to_list() == [True]
    assert fm._drop_flags(ev, bars, 3, 7, 0.30)["drop"].to_list() == [False]
    assert fm._drop_flags(ev, bars, 1, 7, 0.20)["drop"].to_list() == [False]


def test_independent_flags_agree_with_the_count_and_mark_non_overlapping_events() -> None:
    si, name = [0, 3, 5, 10, 1], ["x", "x", "x", "x", "y"]
    flags = stats.independent_flags(si, name, 5)
    assert flags == [True, False, True, True, True]
    assert sum(flags) == stats.independent_events(si, name, 5)


def test_frame_reports_n_independent_per_era_and_in_the_rows(
    store: duckdb.DuckDBPyConnection,
) -> None:
    fr = _build(store)
    f = fr.frame
    # A's 4 consecutive events overlap inside 5 sessions: one is independent; C's likewise
    # (C's last windows pass its last bar but still count as labelled)
    assert f.filter(pl.col("security_id") == "SEC_A")["indep_h5"].sum() == 1
    assert fm.ERA_OUTSIDE not in f["era"].to_list()  # 2019 is inside the 2019-2021 era
    era = fr.manifest["by_era"][0]  # type: ignore[index]
    assert era["events"] == 8 and era["n_independent_h5"] == int(f["indep_h5"].sum())
    assert "n_independent" in fm.format_report(fr, Path("x.parquet"), True)


def test_same_spec_same_fingerprint_and_a_changed_spec_changes_it(
    store: duckdb.DuckDBPyConnection,
) -> None:
    one, two = _build(store), _build(store)
    assert one.fingerprint == two.fingerprint
    assert one.frame.equals(two.frame)
    renamed = _build(store, SPEC.replace("Drop frame", "Another name"))
    assert renamed.fingerprint == one.fingerprint  # a name changes no row
    other = _build(store, SPEC.replace("horizons = [5]", "horizons = [5, 10]"))
    assert other.fingerprint != one.fingerprint
    assert _build(store, frame_insider_sessions=10).fingerprint != one.fingerprint
    assert set(one.frame["fingerprint"].to_list()) == {one.fingerprint}


def test_a_late_ingest_changes_the_fingerprint(store: duckdb.DuckDBPyConnection) -> None:
    before = _build(store).fingerprint
    at = session_close(S[10]) + timedelta(days=200)
    store.execute(
        "UPDATE prices_daily SET ingested_at = ? WHERE security_id = 'SEC_B' AND session = ?",
        [at, S[10]],
    )
    assert _build(store).fingerprint != before


def test_the_fence_stops_every_read_and_label(store: duckdb.DuckDBPyConnection) -> None:
    fenced = fm.build_frame(
        store,
        _settings(fence_date=S[56]),
        parse_question(SPEC.replace("[5]", "[1, 5]")),
        NOW,
    ).frame
    assert fenced["event_date"].max() < S[56]
    ends = fenced["label_end_h5"].drop_nulls()
    assert ends.is_empty() or ends.max() <= session_close(S[55])
    # event 50 exits on 55 (kept); 51..53 would exit at or after the fence: no label, no flag
    got = fenced.filter(pl.col("security_id") == "SEC_A").sort("event_date")
    assert got["ret_h5"].is_null().to_list() == [False, True, True, True]
    assert got["drop_h5"].is_null().to_list() == [False, True, True, True]
    assert got["indep_h5"].is_null().to_list() == [False, True, True, True]


def test_bad_specs_and_settings_are_refused_not_crashed(
    store: duckdb.DuckDBPyConnection,
) -> None:
    none = SPEC.replace("n = 5", "n = 5\n").replace('"below"', '"below"\n') + (
        "[universe]\nmin_price = 1000\n"
    )
    with pytest.raises(QuestionError, match="no events"):
        _build(store, none)
    with pytest.raises(Exception, match="sec_forms_read_enabled"):
        fm.build_frame(
            store,
            Settings(_env_file=None, store={"path": "x"}),
            parse_question(SPEC),
            NOW,
        )
    with pytest.raises(ValueError):
        _settings(frame_insider_sessions=0)
    with pytest.raises(ValueError):
        _settings(frame_drop_fraction=1.5)


def test_forms_before_the_tables_first_known_at_are_unknown_not_zero(
    store: duckdb.DuckDBPyConnection,
) -> None:
    store.execute("DELETE FROM sec_form4_transactions")
    _form4(store, "late", "F9", session_close(S[100]))  # table starts after every event
    f = _build(store).frame
    assert f["ins_buy_filers"].null_count() == f.height
    assert f["f4_known_at_max"].null_count() == f.height


def test_write_is_atomic_idempotent_plain_parquet_and_never_in_the_store(
    store: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    fr = _build(store)
    out = tmp_path / "discovery" / "frames"
    path, written = fm.write_frame(fr, out)
    assert written and path.parent == out
    assert not list(out.glob(".*tmp"))
    stamp = path.stat().st_mtime_ns
    again, written = fm.write_frame(fr, out)
    assert (again, written) == (path, False) and path.stat().st_mtime_ns == stamp
    # any reader: plain duckdb, no TradePartner code
    n = duckdb.connect().execute(f"SELECT count(*) FROM read_parquet('{path}')").fetchone()
    assert n == (fr.frame.height,)
    # a damaged file is rewritten, not trusted
    path.write_bytes(b"not parquet")
    _, written = fm.write_frame(fr, out)
    assert written and pl.read_parquet(path).equals(fr.frame)
    assert (out / (path.stem + ".json")).exists()


def test_cli_writes_beside_the_store_and_leaves_the_store_untouched(tmp_path: Path) -> None:
    db = tmp_path / "data" / "s.duckdb"
    db.parent.mkdir()
    conn = duckdb.connect(str(db))
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn)
    conn.close()
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    spec = tmp_path / "q.toml"
    spec.write_text(SPEC)
    s = _settings(path=str(db))
    app = make_app(settings=lambda: s, clock=lambda: NOW)
    res = CliRunner().invoke(app, ["explore", "frame", str(spec)])
    assert res.exit_code == 0, res.output
    assert "n_independent" in res.output and "8 events" in res.output
    assert len(list((db.parent / "discovery" / "frames").glob("*.parquet"))) == 1
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    # a missing spec file and a damaged one are reported, never a traceback
    gone = CliRunner().invoke(app, ["explore", "frame", str(tmp_path / "nope.toml")])
    assert gone.exit_code == 1 and "explore:" in gone.output
    spec.write_text("this is = not [valid")
    bad = CliRunner().invoke(app, ["explore", "frame", str(spec)])
    assert bad.exit_code == 1 and "explore:" in bad.output


def test_form4_window_has_a_lower_bound_even_near_the_panels_first_session(
    store: duckdb.DuckDBPyConnection,
) -> None:
    # known 200 days before the panel starts: far outside the 63-session window
    old = session_close(S[0]) - timedelta(days=200)
    _form4(store, "old", "F0", old, roles=(False, True, False), tdate=old.date())
    f = _build(store).frame
    a50 = f.filter((pl.col("security_id") == "SEC_A") & (pl.col("event_date") == S[50])).row(
        0, named=True
    )
    assert a50["ins_buy_filers"] == 1 and a50["ins_buy_officer"] == 0
    assert a50["ins_buy_days_since"] < 63
    # control: a window long enough to reach it does count it (the row is readable)
    wide = _build(store, frame_insider_sessions=220).frame
    w50 = wide.filter((pl.col("security_id") == "SEC_A") & (pl.col("event_date") == S[50])).row(
        0, named=True
    )
    assert w50["ins_buy_filers"] == 2


def test_a_window_only_partly_covered_by_the_form4_table_is_unknown(
    store: duckdb.DuckDBPyConnection,
) -> None:
    store.execute("DELETE FROM sec_form4_transactions")
    _form4(store, "start", "F9", session_close(S[48]))  # table starts inside every window
    f = _build(store).frame
    assert f["ins_buy_filers"].null_count() == f.height


def test_a_form4_backfill_changes_the_fingerprint(store: duckdb.DuckDBPyConnection) -> None:
    before = _build(store).fingerprint
    store.execute(
        "UPDATE sec_form4_transactions SET ingested_at = ingested_at + INTERVAL 400 DAY "
        "WHERE accession = 'a1'"
    )
    assert _build(store).fingerprint != before


def test_an_unpriced_purchase_leaves_the_value_unknown_not_zero(
    store: duckdb.DuckDBPyConnection,
) -> None:
    store.execute("UPDATE sec_form4_transactions SET price = NULL WHERE accession = 'a2'")
    f = _build(store).frame.filter(pl.col("security_id") == "SEC_A")
    by = {r["event_date"]: r for r in f.iter_rows(named=True)}
    assert by[S[50]]["ins_buy_value"] == pytest.approx(1000.0)  # priced buy only
    assert by[S[51]]["ins_buy_value"] is None  # the window now holds an unpriced one
    assert by[S[51]]["ins_buy_filers"] == 3
    # and a covered event with no filings at all is still a real zero
    b = _build(store).frame.filter(pl.col("security_id") == "SEC_C")
    assert set(b["ins_buy_value"].to_list()) == {0.0}


def test_adjust_settings_and_split_eras_change_what_the_fingerprint_names(
    store: duckdb.DuckDBPyConnection,
) -> None:
    base = _build(store).fingerprint
    changed = Settings(
        _env_file=None,
        events={"sec_forms_read_enabled": True},
        adjust={"max_prior_close_gap_sessions": 9},
    )
    other = fm.build_frame(store, changed, parse_question(SPEC), NOW)
    assert other.fingerprint != base
    halves = [
        (date(2019, 1, 1), date(2019, 6, 30)),
        (date(2019, 7, 1), date(2019, 12, 31)),
    ]
    f = _build(store, eras=halves).frame
    assert f["era"].unique().to_list() == ["2019-01-01..2019-06-30"]
    eras = {r["era"] for r in _build(store, eras=halves[1:]).manifest["by_era"]}  # type: ignore[attr-defined]
    assert eras == {fm.ERA_OUTSIDE}


def test_a_4a_with_no_original_date_is_not_a_second_buy(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """The filing's form type says 4/A; `dateOfOriginalSubmission` may be missing (#4107)."""
    before = _build(store).frame
    d50 = before.filter((pl.col("security_id") == "SEC_A") & (pl.col("event_date") == S[50])).row(
        0, named=True
    )
    _form4(store, "a1-amend", "F1", session_close(S[49]) - 30 * MIN, roles=(True, False, False))
    known = session_close(S[49]) - 30 * MIN
    store.execute(
        "INSERT INTO sec_filing_events VALUES ('a1-amend', '4/A', ?, ?, 'CIK_A', 'F1', ?, ?, "
        "'x', 'filing')",
        [known, S[40], known, known],
    )
    after = _build(store).frame
    d50_after = after.filter(
        (pl.col("security_id") == "SEC_A") & (pl.col("event_date") == S[50])
    ).row(0, named=True)
    assert d50_after["ins_buy_filers"] == d50["ins_buy_filers"] == 1
    assert d50_after["ins_buy_value"] == pytest.approx(d50["ins_buy_value"])
    assert d50_after["ins_buy_days_since"] == pytest.approx(d50["ins_buy_days_since"])


def test_the_form4_join_only_pairs_filings_inside_each_events_window(
    store: duckdb.DuckDBPyConnection,
) -> None:
    # a long history of in-coverage filings far outside the 63-session window changes nothing
    for i in range(200):
        at = session_close(S[0]) - timedelta(days=150 + i // 2)
        _form4(store, f"h{i}", f"H{i}", at, tdate=at.date(), line=i)
    base = _build(store).frame
    assert base.filter(pl.col("event_date") == S[50])["ins_buy_filers"].max() == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_prior_close_gap_sessions", 9),
        ("max_dividend_to_prior_close", 0.5),
        ("apply_spin_offs", True),
    ],
)
def test_each_adjust_setting_changes_the_fingerprint(
    store: duckdb.DuckDBPyConnection, field: str, value: object
) -> None:
    base = _build(store).fingerprint
    settings = Settings(
        _env_file=None, events={"sec_forms_read_enabled": True}, adjust={field: value}
    )
    assert fm.build_frame(store, settings, parse_question(SPEC), NOW).fingerprint != base


def test_the_adjust_test_list_covers_every_adjust_setting() -> None:
    """A new `adjust` setting must be added to the parametrised test above."""
    from tradepartner.config_data import AdjustConfig

    covered = {"max_prior_close_gap_sessions", "max_dividend_to_prior_close", "apply_spin_offs"}
    assert set(AdjustConfig.model_fields) == covered


def test_rel_volume_feature_reads_each_event_on_its_split_basis(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """#3869: A splits 2-for-1 on S[52] (known at S[40]; raw closes halve, so the events
    stay S[50..53]) and its raw volume doubles: each of A's events reads rel_volume 1. B's volume
    triples on S[52], so a row read from the wrong name would show it."""
    at = session_close(S[40])
    store.execute(
        "UPDATE prices_daily SET open = open / 2, high = high / 2, low = low / 2, "
        "close = close / 2, volume = 2000000 WHERE security_id = 'SEC_A' AND session >= ?",
        [S[52]],
    )
    store.execute(
        "UPDATE prices_daily SET volume = 3000000 WHERE security_id = 'SEC_B' AND session >= ?",
        [S[52]],
    )
    store.execute(
        "INSERT INTO corporate_actions (security_id, action_type, ex_date, ratio_or_amount, "
        "source_action_id, cancelled, known_at, ingested_at, source, provenance) "
        "VALUES ('SEC_A', 'split', ?, 2.0, 'split-a', FALSE, ?, ?, 'test', 'action')",
        [S[52], at, at],
    )
    f = _build(store).frame.filter(pl.col("security_id") == "SEC_A").sort("event_date")
    assert f["event_date"].to_list() == S[50:54]
    assert f["rel_volume"].to_list() == pytest.approx([1.0] * 4)


def test_frame_code_hash_covers_the_statement_derivation(monkeypatch: pytest.MonkeyPatch) -> None:
    """A change to the quarter derivation (#3914) changes every frame's fingerprint."""
    import inspect

    from tradepartner.store import statement_derivation

    before = fm._code_sha256()
    real = inspect.getsource
    monkeypatch.setattr(
        inspect,
        "getsource",
        lambda m: real(m) + ("# edited" if m is statement_derivation else ""),
    )
    assert fm._code_sha256() != before


def test_a_listed_name_month_is_dropped_and_logged(
    store: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    """#4169: SEC_C is listed for its April month, so its events there leave the frame, the
    count is a note and the fingerprint moves; unlisted SEC_A keeps its events."""
    listing = tmp_path / "list.csv"
    listing.write_text(
        "security_id,month,session,bucket,reason\n"
        f"SEC_C,{S[64].replace(day=1).isoformat()},{S[64].isoformat()},a_missing_split,x\n",
        encoding="utf-8",
    )

    def settings(**guard: object) -> Settings:
        return Settings(
            _env_file=None,
            events={"sec_forms_read_enabled": True},
            store={"path": "data/x.duckdb"},
            jump_guard=guard,
        )

    base = fm.build_frame(store, settings(enabled=False), parse_question(SPEC), NOW)
    guarded = fm.build_frame(
        store, settings(exclusions_path=str(listing)), parse_question(SPEC), NOW
    )
    assert base.frame.filter(pl.col("security_id") == "SEC_C").height == 4
    c = guarded.frame.filter(pl.col("security_id") == "SEC_C")
    assert c.filter(pl.col("event_date") >= S[64].replace(day=1)).is_empty()  # own month gone
    assert any(n.startswith("jump guard: 1 name-months") for n in guarded.manifest["notes"])
    assert not any(n.startswith("jump guard: 1 ") for n in base.manifest["notes"])
    assert guarded.frame.filter(pl.col("security_id") == "SEC_A").height == 4
    assert guarded.fingerprint != base.fingerprint


def test_a_screen_read_is_never_guarded_and_an_outcome_window_holding_a_jump_is_dropped(
    store: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    """#4169: `load` guards only when asked (explore run/frame), so the nightly screens and
    the paper control list are unchanged; an event whose window holds a listed jump has no
    outcome."""
    from tradepartner.explore.engine import load

    listing = tmp_path / "list.csv"
    listing.write_text(
        "security_id,month,session,bucket,reason\n"
        f"SEC_C,{S[65].replace(day=1).isoformat()},{S[65].isoformat()},a_missing_split,x\n",
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        events={"sec_forms_read_enabled": True},
        store={"path": "data/x.duckdb"},
        jump_guard={"exclusions_path": str(listing)},
    )
    q = parse_question(SPEC)
    off = load(store, settings, q, NOW, S[119])
    assert not off.p["jbad"].any() and off.jump_months == 0
    on = load(store, settings, q, NOW, S[119], jump_guard=True)
    assert on.p["jbad"].any() and on.jump_months == 1
    f = fm.build_frame(store, settings, q, NOW).frame.filter(pl.col("security_id") == "SEC_C")
    before = f.filter(pl.col("event_date") < S[65].replace(day=1))
    assert before.height == 1
    near = before.filter(pl.col("event_date") == S[60])  # S[60] + 5 reaches S[65]
    assert near["ret_h5"].null_count() == near.height
