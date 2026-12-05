"""The weekly note (#3784 component I): a golden file for the text, the "can't tell yet"
rule, n and n_independent on every grouped number, agreement kept apart from accuracy, and
an edge that reads only what was known at the run time and never crashes on a bad source."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
import typer.main
from typer.testing import CliRunner

from tradepartner.config import Settings
from tradepartner.discovery import attribution as at
from tradepartner.discovery import note, note_cmd, records
from tradepartner.picks import journal
from tradepartner.picks import ledger as lg

from .test_attribution import ASOF, LATER, NOW, TICKERS, _app, _book, _pred, _resolve, _store

GOLDEN = Path(__file__).parent / "golden" / "weekly_note.md"
RUN = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)


def _data() -> note.NoteData:
    cfg_fig = note.Figure
    return note.NoteData(
        now=RUN,
        session=RUN.date(),
        books=(
            note.BookLine(
                "slow",
                "slow: +1.2% vs SPY +0.8% since 2026-11-02, 5 lists, beats 61 of 100 random lists",
                "drawdown 3.1% against SPY 2.0%",
                "switch open, reconcile ok 2026-12-04T21:00:00+00:00",
                "Return on invested capital, 2026-11-02 to 2026-12-04 (22 snapshot intervals, "
                "average capital $9,000, the larger of each interval's opening and closing "
                "gross): book +1.50% (P&L $+135), SPY on the same capital "
                "+0.90% ($+81), difference +0.60%. Price return, from the journal's own "
                "snapshots; a short window is a gauge, not evidence.",
            ),
        ),
        management=(
            note.ManagementView(
                "slow",
                note.RiskView(date(2026, 12, 4), 20, ("AAA", 0.05), ("BBB", 0.12), 20.0, 14.5,
                              "sample correlations"),
                (("aged_out", 2, 5), ("skeptic_cut", 4, 31)),
                34, 9, -0.031, 0.042, 0.018,
            ),
        ),
        ledgers=(
            note.LedgerView(
                "slow", 140, 12, 52, 9, 3,
                (
                    ("analyst", cfg_fig(40, 11, 0.004, 0.003)),
                    ("screen", cfg_fig(12, 5, -0.001, 0.004)),
                ),
                note.Paired(0.003, 0.004, 14, 40, 38),
                note.Agreement(40, 20, note.Figure(60, 12, 40 / 60, 0.05)),
            ),
        ),
        attributions=(
            note.AttributionView(
                "slow", 52, 80, 5,
                (("total (direction-adjusted return)", cfg_fig(52, 12, 0.006, 0.004)),
                 ("market", cfg_fig(52, 12, 0.004, 0.003))),
                ("source=analyst pick vs market: +0.0021 (t=+2.1; n=40, n_independent=11)",),
            ),
        ),
        findings=(
            note.FindingLine("f-1", "null", "null", "return", "insider buys: no effect", 400, 90,
                             datetime(2026, 12, 2, 15, 0, tzinfo=UTC), 40),
            note.FindingLine("f-2", "lead", "information_value", "business", "issuance",
                             900, 300, datetime(2026, 11, 20, 15, 0, tzinfo=UTC), 40),
        ),
        data_gaps=("data gap: \"no operating income facts\"",),
        status_text="discovery OK: nightly 2026-12-04 ok | slow: switch open, reconcile never",
    )  # fmt: skip


def test_golden_note() -> None:
    text = note.render(_data(), note.NoteConfig())
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.write_text(text, encoding="utf-8")
    assert text == GOLDEN.read_text(encoding="utf-8")
    first = text.splitlines()[0]
    assert first.startswith("What changed this week:") and first.endswith(".")


def test_cant_tell_yet_under_two_standard_errors_and_at_or_above() -> None:
    cfg = note.NoteConfig()
    under = note.lead_line(note.Paired(0.03, 0.02, 20, 40, 40), cfg)
    assert "Can't tell yet" in under and "n_independent=20" in under
    over = note.lead_line(note.Paired(0.05, 0.02, 20, 40, 40), cfg)
    assert "Can't tell yet" not in over and "ahead of" in over
    behind = note.lead_line(note.Paired(-0.05, 0.02, 20, 40, 40), cfg)
    assert "behind" in behind
    assert "Can't tell yet" in note.lead_line(note.Paired(0.5, None, 1, 40, 40), cfg)
    assert "Can't tell yet" in note.lead_line(note.Paired(None, None, 0, 0, 0), cfg)


def test_a_number_under_the_floor_is_held_back_but_still_shows_both_counts() -> None:
    cfg = note.NoteConfig()
    few = note.show(note.Figure(29, 6, 0.5, 0.1), cfg)
    assert "held back" in few and "n=29" in few and "n_independent=6" in few and "0.5" not in few
    enough = note.show(note.Figure(30, 6, 0.5, 0.1), cfg)
    assert "95% interval +0.2429 to +0.7571" in enough and "n=30, n_independent=6" in enough
    assert "no interval" in note.show(note.Figure(30, 1, 0.5, None), cfg)
    held = note.lead_line(note.Paired(0.5, 0.01, 20, 29, 40), cfg)
    assert "held back" in held and "Can't tell yet" in held  # a big gap on few rows says nothing


def test_the_note_says_30_is_a_floor_and_agreement_is_not_accuracy() -> None:
    text = note.render(_data(), note.NoteConfig())
    assert "30 rows is a display floor, not evidence" in text
    assert "not how often either is right" in text
    assert "accuracy" not in note.agreement_line(
        note.Agreement(40, 20, note.Figure(60, 12, 40 / 60, 0.05)), note.NoteConfig()
    )
    assert "held back" in note.agreement_line(
        note.Agreement(3, 1, note.Figure(4, 2, 0.75, 0.1)), note.NoteConfig()
    )


def test_chance_passes_use_the_two_sided_bar() -> None:
    assert note.chance_passes(100, 2.0) == pytest.approx(4.55, abs=0.01)
    assert note.chance_passes(0, 2.0) == 0.0


@pytest.mark.parametrize(
    "var,val", [("NOTE_TELL_SE", "0"), ("NOTE_MIN_GROUP_N", "0"), ("NOTE_INTERVAL_LEVEL", "1.5"),
                ("NOTE_LOOK_BACK_DAYS", "0")]
)  # fmt: skip
def test_bad_config_is_refused_at_load(
    var: str, val: str, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(var, val)
    r = CliRunner().invoke(_app(settings, RUN), ["discovery", "weekly-note"])
    assert r.exit_code == 1 and "weekly-note" in r.output


# ---- the edge --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEDGER_CONTROL_N", "0")


@pytest.fixture
def floor1(monkeypatch: pytest.MonkeyPatch) -> None:
    """Print every figure (the floor is tested on its own above)."""
    monkeypatch.setenv("NOTE_MIN_GROUP_N", "1")


def _note(settings: Settings, now: datetime) -> tuple[str, str]:
    r = CliRunner().invoke(_app(settings, now), ["discovery", "weekly-note"])
    assert r.exit_code == 0, r.output
    path = (
        note_cmd.notes_dir(settings)
        / f"weekly-note-{now.astimezone(note_cmd.nightly.NEW_YORK).date()}.md"
    )
    return r.output, path.read_text(encoding="utf-8")


@pytest.mark.usefixtures("floor1")
def test_a_real_book_flows_through_the_note(settings: Settings, tmp_path: Path) -> None:
    up = {t: (50.0, 50.0) for t in TICKERS}
    _store(settings, {"AAA": {**up, ASOF: (50.0, 50.0)}})
    _book(tmp_path, [_pred(), _pred(ticker="BBB", security_id="BBB", source="skeptic_cut")])
    _resolve(settings)
    out, text = _note(settings, LATER)
    assert out.splitlines()[0].startswith("What changed this week:")
    assert "2 resolved" in text.splitlines()[0] or "1 resolved" in text.splitlines()[0]
    assert "n_independent=" in text and "the skeptic kept 1 of 2" in text
    assert "Can't tell yet" in text
    assert "written to" in out
    assert not list(note_cmd.notes_dir(settings).glob("*.tmp"))


@pytest.mark.usefixtures("floor1")
def test_nothing_known_after_the_run_time_is_read(settings: Settings, tmp_path: Path) -> None:
    _store(settings, {})
    _book(tmp_path, [_pred()])
    _resolve(settings)  # its resolution row is stamped LATER
    before = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    _, early = _note(settings, before)
    assert "0 resolved" in early.splitlines()[0]
    assert "analyst: mean excess" not in early
    _, later = _note(settings, LATER)
    assert "1 resolved" in later.splitlines()[0] and "analyst: mean excess" in later


def _finding(
    path: Path, known_at: datetime, kind: str = "null", gaps: list[str] | None = None
) -> None:
    records.append_finding(
        path,
        {
            "known_at": known_at.isoformat(), "question_id": "q", "look_ids": [f"l{known_at}"],
            "kind": kind, "target": "return", "statement": "insiders: <b>nothing</b>",
            "engine": "campaign", "n_events": 100, "n_independent": 20, "looks_total": 7,
            "data_gaps": gaps or [],
        },
    )  # fmt: skip


def test_the_invested_read_is_utc_under_a_new_york_shell(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4159: `read_invested` opens the store itself; a New York-time shell must not move a
    TIMESTAMPTZ read off UTC. The connection is pinned when the read gets it, not only when
    the test opens the store."""
    import time

    _store(settings, {})
    known = datetime(2026, 11, 30, 22, 0, tzinfo=UTC)  # the store's newest known_at
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "INSERT INTO prices_daily (security_id, session, open, high, low, close, volume, "
            "known_at, ingested_at, source, provenance) VALUES "
            "('SPY', '2026-11-30', 50, 50, 50, 50, 1000000, ?, ?, 'x', 'bar')",
            [known, known],
        )
    snaps = [
        {"row": journal.SNAPSHOT, "session": "2026-11-30", "equity": 1000.0,
         "positions": [{"shares": 10, "mark": 50.0}]},
        {"row": journal.SNAPSHOT, "session": "2026-12-01", "equity": 1100.0,
         "positions": [{"shares": 20, "mark": 50.0}]},
    ]  # fmt: skip
    seen: list[datetime] = []
    real = note_cmd.load_series

    def spy(conn: duckdb.DuckDBPyConnection, *args: object, **kwargs: object) -> object:
        seen.append(conn.execute("SELECT max(known_at) FROM prices_daily").fetchone()[0])  # type: ignore[index]
        return real(conn, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(note_cmd, "load_series", spy)
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        got = note_cmd.read_invested(snaps, settings.store.path, datetime(2026, 12, 2, tzinfo=UTC))
    finally:
        monkeypatch.undo()
        time.tzset()
    assert seen and seen[0].utcoffset() == timedelta(0), seen
    assert got is not None


@pytest.mark.usefixtures("floor1")
def test_findings_and_gaps_are_read_as_known_and_text_is_inert(
    settings: Settings, tmp_path: Path
) -> None:
    path = records.findings_path(settings.store.path)
    _finding(path, LATER - timedelta(days=2), gaps=["no operating income"])
    _finding(path, LATER + timedelta(days=1), gaps=["a future gap"])
    _, text = _note(settings, LATER)
    assert "1 new finding" in text.splitlines()[0] and "<b>" not in text
    assert "no operating income" in text and "a future gap" not in text
    assert "7 looks to date" in text
    assert "n_events=100, n_independent=20" in text


def test_a_broken_findings_chain_is_the_one_thing_that_needs_you(
    settings: Settings, tmp_path: Path
) -> None:
    path = records.findings_path(settings.store.path)
    _finding(path, NOW)
    row = json.loads(path.read_text().splitlines()[0])
    row["statement"] = "edited"
    path.write_text(json.dumps(row) + "\n")
    _, text = _note(settings, LATER)
    assert text.splitlines()[1].startswith("Needs you: the findings register could not be read")


def test_a_missing_store_and_ledger_become_gaps_not_a_crash(settings: Settings) -> None:
    _, text = _note(settings, LATER)
    assert "no store at" in text and "has no predictions yet" in text
    assert "No book scoreboard could be read" in text


def test_a_list_with_no_close_since_entry_is_named_in_the_note(
    settings: Settings, tmp_path: Path
) -> None:
    from tradepartner.picks import record as rec
    from tradepartner.picks.rules import parse_pick_file

    _store(settings, {})
    import duckdb

    with duckdb.connect(settings.store.path) as conn:  # no bar from the 2026-12-14 entry on
        conn.execute("DELETE FROM prices_daily WHERE session >= DATE '2026-12-14'")
    d = tmp_path / "data" / "picks"
    text = (
        "list_date: 2026-12-11\nmodel: m1\nprompt_version: p1\nticker,weight,reason\nAAA,0.05,x\n"
    )
    rec.store_list(d, parse_pick_file(text), datetime(2026, 12, 11, 22, tzinfo=UTC), 26)
    _, note_text = _note(settings, LATER)
    assert "Book daily: list 2026-12-11 started; no close since entry yet" in note_text
    assert "No book scoreboard could be read" not in note_text


def test_a_book_with_a_list_but_no_close_since_entry_is_named_not_empty() -> None:
    d = note.NoteData(
        now=RUN,
        session=RUN.date(),
        pending_books=(("slow", date(2026, 12, 4)),),
        unread=("book control has no predictions yet",),
    )
    text = note.render(d, note.NoteConfig())
    assert "- Book slow: list 2026-12-04 started; no close since entry yet" in text
    assert "No book scoreboard could be read" not in text
    none = note.render(
        note.NoteData(now=RUN, session=RUN.date(), unread=d.unread), note.NoteConfig()
    )
    assert "- No book scoreboard could be read." in none


def test_a_torn_ledger_line_is_reported_not_raised(settings: Settings, tmp_path: Path) -> None:
    _store(settings, {})
    d = tmp_path / "data" / "picks"
    d.mkdir(parents=True)
    (d / lg.PREDICTIONS).write_text('{"id": "x"\n')
    _, text = _note(settings, LATER)
    assert text.splitlines()[1].startswith("Needs you: ledger slow could not be read")


def test_the_write_is_atomic_and_unique(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.replace
    first = note_cmd.write_note(tmp_path, "n.md", "one")
    assert first.read_text() == "one"

    def boom(*_a: object) -> None:
        raise OSError("disk")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        note_cmd.write_note(tmp_path, "n.md", "two")
    assert first.read_text() == "one" and [p.name for p in tmp_path.iterdir()] == ["n.md"]
    names: list[str] = []
    monkeypatch.setattr(os, "replace", lambda a, b: (names.append(str(a)), real(a, b)))
    note_cmd.write_note(tmp_path, "n.md", "three")
    note_cmd.write_note(tmp_path, "n.md", "four")
    assert len(set(names)) == 2  # each run its own temporary file


def test_few_clusters_need_more_than_two_standard_errors() -> None:
    cfg = note.NoteConfig()
    assert note.t_quantile(0.975, 1) == pytest.approx(12.706, abs=0.01)
    assert note.t_quantile(0.975, 19) == pytest.approx(2.093, abs=0.005)
    # 2.5 se is plenty with 20 clusters, nothing with 3 (t crit 4.3)
    assert "Can't tell yet" not in note.lead_line(note.Paired(0.05, 0.02, 20, 40, 40), cfg)
    few = note.lead_line(note.Paired(0.05, 0.02, 3, 40, 40), cfg)
    assert "Can't tell yet" in few and "n_independent=3" in few
    wide = note.show(note.Figure(40, 3, 0.5, 0.1), cfg)
    assert "+0.0697 to +0.9303" in wide  # 0.5 -/+ 4.303 * 0.1


def test_campaign_findings_are_not_passes_and_looks_are_not_mixed() -> None:
    d = _data()
    camp = note.FindingLine(
        "f-3", "lead", "effect", "return", "outside", 10, 5, RUN - timedelta(days=1), 9, "campaign"
    )
    d = note.NoteData(**{**d.__dict__, "findings": (*d.findings, camp)})
    text = note.render(d, note.NoteConfig())
    assert "2 new findings (0 passed the code's rule)" in text.splitlines()[0]
    assert "49 looks to date, 1 passed" in text  # 40 explore + 9 campaign, summed by engine


def test_suspect_and_superseded_findings_are_not_listed_as_added_information() -> None:
    d = _data()
    stale = (
        note.FindingLine("f-3", "suspect", "information_value", "risk", "x", 9, 9, RUN, 1),
        note.FindingLine("f-4", "superseded", "information_value", "risk", "y", 9, 9, RUN, 1),
    )
    d = note.NoteData(**{**d.__dict__, "findings": (*d.findings, *stale)})
    text = note.render(d, note.NoteConfig())
    line = next(x for x in text.splitlines() if x.startswith("- Data sources that added"))
    assert "f-2" in line and "f-3" not in line and "f-4" not in line
    assert "1 suspect" in text and "1 superseded" in text  # still counted, flagged by status


def test_the_all_tag_is_a_hotspot_group_and_hostile_errors_are_inert(
    settings: Settings, tmp_path: Path
) -> None:
    rows = [
        at.attribute_one(_pred(asof=ASOF - timedelta(days=30 * i)), 0.1 + i * 1e-3, 0.0, 0.0, 0.0)
        for i in range(8)
    ]
    view = note_cmd.attribution_view(
        rows, {"unresolved": 0, "unattributable": 0}, "slow", note.NoteConfig(min_group_n=4)
    )
    assert view.parts and any("n_independent=" in h for h in view.hotspots)
    _store(settings, {})
    d = tmp_path / "data" / "picks"
    d.mkdir(parents=True)
    (d / lg.PREDICTIONS).write_text("\x1b[31m<script>x</script>\n")
    _, text = _note(settings, LATER)
    assert "<script>" not in text and "\x1b" not in text


def test_every_command_the_launchd_plists_call_exists() -> None:
    root = typer.main.get_command(_app(Settings(_env_file=None), RUN))
    plists = sorted((Path(__file__).parents[2] / "scripts" / "launchd").glob("*.plist"))
    assert plists
    called = 0
    for plist in plists:
        for group, cmd in re.findall(
            r"tradepartner ([a-z][a-z-]*) ([a-z][a-z-]*)", plist.read_text()
        ):
            called += 1
            sub = root.commands.get(group)  # type: ignore[attr-defined]
            assert sub is not None and cmd in sub.commands, f"{plist.name}: {group} {cmd}"  # type: ignore[attr-defined]
    assert called >= 4


def test_the_agreement_rate_carries_the_same_interval_as_every_other_number() -> None:
    cfg = note.NoteConfig()
    line = note.agreement_line(note.Agreement(40, 20, note.Figure(60, 12, 40 / 60, 0.05)), cfg)
    assert "interval" in line and "n=60, n_independent=12" in line and "kept 40 of 60" in line
    one = note.agreement_line(note.Agreement(40, 20, note.Figure(60, 1, 40 / 60, None)), cfg)
    assert "no interval" in one


def test_the_paired_independence_counts_only_the_matched_cells() -> None:
    far = ASOF - timedelta(days=200)
    near = [_pred(source="analyst"), _pred(source="screen", ticker="BBB", security_id="BBB")]
    lone = _pred(asof=far, source="analyst")  # no unpicked row on its date: not in the pair
    a = [lg.Scored(near[0], 0.01), lg.Scored(lone, 0.02)]
    b = [lg.Scored(near[1], 0.0)]
    assert note_cmd.matched_clusters(a, b) == 1
    assert note.clusters([r.pred for r in [*a, *b]]) == 2  # the old count, which overstated it


def test_hotspot_means_print_with_an_interval() -> None:
    rows = [
        at.attribute_one(_pred(asof=ASOF - timedelta(days=30 * i)), 0.1 + i * 1e-3, 0.0, 0.0, 0.0)
        for i in range(8)
    ]
    cfg = note.NoteConfig(min_group_n=4)
    view = note_cmd.attribution_view(rows, {"unresolved": 0, "unattributable": 0}, "slow", cfg)
    assert view.hotspots and all("interval" in h for h in view.hotspots)


def test_a_hotspot_with_a_zero_mean_does_not_drop_the_section() -> None:
    cfg = note.NoteConfig(min_group_n=4)
    rows = [
        at.attribute_one(_pred(asof=ASOF - timedelta(days=30 * i)), 0.0, 0.0, 0.0, 0.0)
        for i in range(8)
    ]
    view = note_cmd.attribution_view(rows, {"unresolved": 0, "unattributable": 0}, "slow", cfg)
    assert view.parts  # no ZeroDivisionError
