"""Tests for tradepartner.repair (#819): removing the Alpaca rows the
resolver no longer assigns to their security (a reused ticker's bars on a
delisted security), in one recorded transaction."""

from __future__ import annotations

import csv
import dataclasses
import inspect
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
import pytest
from conftest import open_paper_window
from typer.testing import CliRunner

from tradepartner import cli, repair
from tradepartner.adapters.filings import FilingHeader
from tradepartner.calendar import next_session, previous_session, session_close
from tradepartner.config import Settings
from tradepartner.health import last_ingests
from tradepartner.repair import (
    REPAIR,
    REPAIRED,
    RepairRefused,
    misattributed,
    repair_resolution,
    store_resolver,
)
from tradepartner.store import registry
from tradepartner.store.asof import adjusted_prices_as_of, live_actions_as_of, prices_as_of
from tradepartner.store.db import insert_row, open_for_write
from tradepartner.store.delistings import listing_ends_as_of
from tradepartner.store.dividend_reviews import ReviewedGroup
from tradepartner.store.retracted_rows import restore
from tradepartner.store.retraction import retraction
from tradepartner.store.schema import init_schema

RUN = datetime(2026, 10, 4, 18, tzinfo=UTC)
FILED = datetime(2021, 5, 21, 20, 30, tzinfo=UTC)
EFFECTIVE = date(2021, 5, 31)
DEAD, LIVE = "0000000001", "0000000002"
#: The data release every real run in the `store` fixture runs inside (T140c).
REL = "repair-test"


def _open_release(settings: Settings, name: str = REL) -> None:
    """Open the data release `name` on the store, the store itself as its backup."""
    with open_for_write(settings) as conn:
        init_schema(conn)
        registry.open_data_release(conn, conn, name=name, backup_path="b.duckdb", reason="#1319")


def _close_release(settings: Settings, name: str = REL) -> None:
    with open_for_write(settings) as conn:
        registry.close_data_release(
            conn, name=name, sessions_from=date(2021, 6, 1), sessions_to=date(2021, 6, 2)
        )


def _listing(sid: str, ticker: str, valid_from: date) -> dict[str, Any]:
    return {
        "security_id": sid,
        "ticker": ticker,
        "exchange": "NYSE",
        "class_title": "Common Stock",
        "valid_from": valid_from,
        "known_at": datetime(valid_from.year, valid_from.month, valid_from.day, 21, tzinfo=UTC),
        "ingested_at": RUN,
        "source": "edgar",
        "provenance": "filing",
    }


def _bar(
    sid: str,
    session: date,
    *,
    close: float = 10.0,
    known: datetime | None = None,
    source: str = "alpaca_sip",
) -> dict[str, Any]:
    known = known or session_close(session)
    return {
        "security_id": sid,
        "session": session,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": 1_000,
        "known_at": known,
        "ingested_at": RUN,
        "source": source,
        "provenance": "bar",
    }


def _dividend(sid: str, ex_date: date) -> dict[str, Any]:
    known = session_close(previous_session(ex_date))
    return {
        "security_id": sid,
        "action_type": "dividend",
        "ex_date": ex_date,
        "ratio_or_amount": 0.25,
        "announced_at": None,
        "source_action_id": f"id-{sid}-{ex_date}",
        "cancelled": False,
        "known_at": known,
        "ingested_at": RUN,
        "source": "alpaca",
        "provenance": "action",
    }


HEIR = "0000000077"


def _build(settings: Settings, *, heir: bool) -> Settings:
    """DEAD lists GONE from 2019 and is delisted from 2021-05-31; another
    equity's GONE bars and dividend sit on it after that day. LIVE trades.
    With `heir`, HEIR lists GONE from 2021-06-01, so the stale bars have a
    receiver (moved); without it no id receives them (orphans, #3265)."""
    with open_for_write(settings) as conn:
        init_schema(conn)
        for row in (
            _listing(DEAD, "GONE", date(2019, 1, 2)),
            _listing(LIVE, "LIVE", date(2019, 1, 2)),
            *([_listing(HEIR, "GONE", date(2021, 6, 1))] if heir else []),
        ):
            insert_row(conn, "listings", row)
        insert_row(
            conn,
            "delistings",
            {
                "security_id": DEAD,
                "form": "25-NSE",
                "class_title": "Common Stock",
                "exchange": "NYSE",
                "filed_at": FILED,
                "effective_on": EFFECTIVE,
                "known_at": FILED,
                "ingested_at": RUN,
                "source": "edgar",
                "provenance": "filing",
            },
        )
        for row in (
            _bar(DEAD, date(2021, 5, 27)),
            _bar(DEAD, date(2021, 6, 1), close=25.0),
            _bar(DEAD, date(2021, 6, 1), close=26.0, known=datetime(2021, 6, 3, tzinfo=UTC)),
            _bar(DEAD, date(2021, 6, 2), close=25.5),
            _bar(DEAD, date(2021, 6, 3), source="fixture"),  # another source: never touched
            _bar(LIVE, date(2021, 6, 1)),
        ):
            insert_row(conn, "prices_daily", row)
        insert_row(conn, "corporate_actions", _dividend(DEAD, date(2021, 5, 20)))
        insert_row(conn, "corporate_actions", _dividend(DEAD, date(2021, 6, 15)))
    _open_release(settings)
    return settings


@pytest.fixture
def store(settings: Settings) -> Settings:
    """The store whose stale bars are received by HEIR (moved, not orphans)."""
    return _build(settings, heir=True)


@pytest.fixture
def orphan_store(settings: Settings) -> Settings:
    """The same store with no heir: no id receives the stale bars."""
    return _build(settings, heir=False)


def _rows(settings: Settings, sql: str) -> list[tuple[Any, ...]]:
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        return conn.execute(sql).fetchall()


def _bars(settings: Settings) -> list[tuple[Any, ...]]:
    return _rows(
        settings,
        "SELECT security_id, session, close, source FROM prices_daily "
        "ORDER BY security_id, session, known_at",
    )


def test_a_dry_run_counts_and_changes_nothing(store: Settings) -> None:
    before = _bars(store)
    result = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert (result.bar_rows, result.action_rows) == (3, 1)
    assert sorted(result.found.bars) == [(DEAD, date(2021, 6, 1)), (DEAD, date(2021, 6, 2))]
    assert (result.bar_keys_checked, result.action_keys_checked) == (4, 2)
    assert result.summary().startswith("would retract 3 bar rows (2 of 4 keys) and 1 action rows")
    assert _bars(store) == before
    assert _rows(store, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_the_repair_deletes_every_revision_of_a_misattributed_row(store: Settings) -> None:
    result = repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL)
    assert (result.bar_rows, result.action_rows) == (3, 1)
    assert _bars(store) == [
        (DEAD, date(2021, 5, 27), 10.0, "alpaca_sip"),
        (DEAD, date(2021, 6, 3), 10.0, "fixture"),
        (LIVE, date(2021, 6, 1), 10.0, "alpaca_sip"),
    ]
    assert _rows(store, "SELECT security_id, ex_date FROM corporate_actions") == [
        (DEAD, date(2021, 5, 20))
    ]


def test_the_repair_is_recorded_and_never_reads_as_a_fresh_ingest(store: Settings) -> None:
    result = repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL)
    [(source, status, mode, message)] = _rows(
        store, "SELECT source, status, mode, message FROM ingestion_runs"
    )
    assert (source, status, mode) == ("alpaca", REPAIRED, REPAIR)
    assert status != "ok"  # execution and health read only ok runs as fresh
    assert message == f"{result.summary()}; release {REL}"
    assert f"on 1 securities: {DEAD}" in message


def test_a_second_repair_deletes_nothing(store: Settings) -> None:
    repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL)
    again = repair_resolution(store, clock=lambda: RUN, expect=(0, 0), release=REL)
    assert (again.bar_rows, again.action_rows) == (0, 0)
    assert again.found.securities == ()


def test_the_verdict_is_the_ingest_resolvers(store: Settings) -> None:
    with duckdb.connect(store.store.path, read_only=True) as conn:
        resolver = store_resolver(conn, RUN, store)
    assert resolver.resolve("GONE", date(2021, 5, 28)) == DEAD
    assert resolver.resolve("GONE", EFFECTIVE) is None
    found = misattributed(
        resolver,
        [(DEAD, date(2021, 5, 28), 1), (DEAD, date(2021, 6, 1), 2), (LIVE, date(2021, 6, 1), 1)],
        [(DEAD, date(2021, 6, 1), 1)],  # resolves on 2021-05-28, before the effective day
    )
    assert dict(found.bars) == {(DEAD, date(2021, 6, 1)): 2}
    assert dict(found.actions) == {}


def test_the_command_dry_run_and_repair(store: Settings) -> None:
    app = cli.make_app(settings=lambda: store, clock=lambda: RUN)
    runner = CliRunner()
    dry = runner.invoke(app, ["repair-resolution", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert dry.output.startswith("would retract 3 bar rows")
    assert f"  {DEAD}: 3 bar rows 2021-06-01..2021-06-02, 1 action rows" in dry.output
    unguarded = runner.invoke(app, ["repair-resolution"])
    assert unguarded.exit_code != 0
    assert len(_bars(store)) == 6
    stale = [
        "repair-resolution",
        *("--expect-bar-rows", "2", "--expect-action-rows", "1", "--release", REL),
    ]
    refused = runner.invoke(app, stale)
    assert refused.exit_code == 1
    assert "repair refused" in refused.output
    assert len(_bars(store)) == 6
    expect = ["--expect-bar-rows", "3", "--expect-action-rows", "1"]
    unreleased = runner.invoke(app, ["repair-resolution", *expect])
    assert unreleased.exit_code == cli.USAGE_ERROR
    assert "--release" in unreleased.output
    other = runner.invoke(app, ["repair-resolution", *expect, "--release", "other"])
    assert other.exit_code == 1
    assert f"no open data release named 'other' (release {REL!r} is open)" in other.output
    assert len(_bars(store)) == 6
    done = runner.invoke(app, ["repair-resolution", *expect, "--release", REL])
    assert done.exit_code == 0, done.output
    assert done.output.startswith("retracted 3 bar rows")
    assert len(_bars(store)) == 3


def test_the_command_refuses_a_missing_store(settings: Settings) -> None:
    app = cli.make_app(settings=lambda: settings, clock=lambda: RUN)
    result = CliRunner().invoke(
        app,
        [
            "repair-resolution",
            *("--expect-bar-rows", "0", "--expect-action-rows", "0", "--release", REL),
        ],
    )
    assert result.exit_code == 1
    assert "no store" in result.output


def test_a_repair_needs_the_dry_runs_counts(store: Settings) -> None:
    before = _bars(store)
    with pytest.raises(ValueError, match="dry run"):
        repair_resolution(store, clock=lambda: RUN)
    with pytest.raises(RepairRefused):
        repair_resolution(store, clock=lambda: RUN, expect=(3, 0), release=REL)
    assert _bars(store) == before
    assert _rows(store, "SELECT count(*) FROM corporate_actions") == [(2,)]
    assert _rows(store, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_a_delete_that_misses_its_count_rolls_everything_back(
    store: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # safety-reviewer on #830: never a partial repair.
    real = repair._delete

    def short(*args: Any, **kwargs: Any) -> int:
        return real(*args, **kwargs) - 1

    monkeypatch.setattr(repair, "_delete", short)
    before = _bars(store)
    with pytest.raises(RuntimeError, match="rolled back"):
        repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL)
    assert _bars(store) == before
    assert _rows(store, "SELECT count(*) FROM corporate_actions") == [(2,)]
    assert _rows(store, "SELECT count(*) FROM ingestion_runs") == [(0,)]


# --- T140c: every real repair runs inside an open data release ---


def test_a_repair_writes_only_inside_the_open_release_of_its_name(store: Settings) -> None:
    before = _bars(store)
    with pytest.raises(ValueError, match="named data release"):
        repair_resolution(store, clock=lambda: RUN, expect=(3, 1))
    with pytest.raises(RepairRefused, match=f"'other' \\(release {REL!r} is open\\)"):
        repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release="other")
    _close_release(store)
    with pytest.raises(RepairRefused, match="no release is open"):
        repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL)
    assert _bars(store) == before
    assert _rows(store, "SELECT count(*) FROM corporate_actions") == [(2,)]
    assert _rows(store, "SELECT count(*) FROM ingestion_runs") == [(0,)]
    # A dry run needs no release.
    assert repair_resolution(store, clock=lambda: RUN, dry_run=True).bar_rows == 3


JUNE = (date(2021, 6, 1), date(2021, 6, 15))


def _delete_bars(settings: Settings, **kwargs: Any) -> repair.BarsDeleted:
    first, last = JUNE
    args: dict[str, Any] = {"security_id": DEAD, "sessions_from": first, "sessions_to": last}
    return repair.delete_bars(settings, clock=lambda: RUN, **(args | kwargs))


def test_delete_bars_dry_run_counts_every_revision_and_changes_nothing(store: Settings) -> None:
    before = _bars(store)
    result = _delete_bars(store, dry_run=True)
    assert (result.bar_rows, result.action_rows) == (3, 1)
    assert result.bar_sessions == (date(2021, 6, 1), date(2021, 6, 2))
    assert result.ex_dates == (date(2021, 6, 15),)
    assert result.summary() == (
        f"would retract 3 bar rows on 2 sessions 2021-06-01..2021-06-02 and 1 action rows "
        f"(ex-dates 2021-06-15) of {DEAD} in 2021-06-01..2021-06-15"
    )
    assert _bars(store) == before
    assert _rows(store, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_delete_bars_deletes_the_range_every_revision_and_records_the_run(
    store: Settings,
) -> None:
    result = _delete_bars(store, expect=(3, 1), release=REL)
    assert _bars(store) == [
        (DEAD, date(2021, 5, 27), 10.0, "alpaca_sip"),  # before the range
        (DEAD, date(2021, 6, 3), 10.0, "fixture"),  # another source
        (LIVE, date(2021, 6, 1), 10.0, "alpaca_sip"),  # another security
    ]
    assert _rows(store, "SELECT security_id, ex_date FROM corporate_actions") == [
        (DEAD, date(2021, 5, 20))
    ]
    [(source, status, mode, rows, message)] = _rows(
        store, "SELECT source, status, mode, rows_added, message FROM ingestion_runs"
    )
    assert (source, status, mode, rows) == ("alpaca", REPAIRED, REPAIR, 0)
    assert message == f"{result.summary()}; release {REL}"
    assert message.startswith("retracted 3 bar rows")


def test_delete_bars_refuses_and_deletes_nothing(store: Settings) -> None:
    before = _bars(store)
    with pytest.raises(ValueError, match="dry run"):
        _delete_bars(store, release=REL)
    with pytest.raises(ValueError, match="named data release"):
        _delete_bars(store, expect=(3, 1))
    with pytest.raises(ValueError, match="not an XNYS session"):
        _delete_bars(store, sessions_to=date(2021, 6, 5), dry_run=True)  # a Saturday
    with pytest.raises(ValueError, match="is after"):
        _delete_bars(store, sessions_from=date(2021, 6, 15), sessions_to=date(2021, 6, 1))
    with pytest.raises(RepairRefused, match="not the expected"):
        _delete_bars(store, expect=(2, 1), release=REL)
    with pytest.raises(RepairRefused, match="no security"):
        _delete_bars(store, security_id="0000009999", expect=(0, 0), release=REL)
    with pytest.raises(RepairRefused, match="named 'other'"):
        _delete_bars(store, expect=(3, 1), release="other")
    _close_release(store)
    with pytest.raises(RepairRefused, match="no release is open"):
        _delete_bars(store, expect=(3, 1), release=REL)
    assert _bars(store) == before
    assert _rows(store, "SELECT count(*) FROM corporate_actions") == [(2,)]
    assert _rows(store, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_delete_bars_that_misses_its_count_rolls_everything_back(
    store: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = repair._delete
    monkeypatch.setattr(repair, "_delete", lambda *a, **k: real(*a, **k) - 1)
    before = _bars(store)
    with pytest.raises(RuntimeError, match="rolled back"):
        _delete_bars(store, expect=(3, 1), release=REL)
    assert _bars(store) == before
    assert _rows(store, "SELECT count(*) FROM corporate_actions") == [(2,)]
    assert _rows(store, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_a_delete_is_not_a_revision(store: Settings) -> None:
    """The deleted key is gone at every as-of time, the rest reads as it did,
    and no row is written to `prices_daily`: the look-ahead rules are
    unchanged, nothing new is visible at any T."""
    times = [session_close(date(2021, 6, 1)), datetime(2021, 6, 3, tzinfo=UTC), RUN]

    def read(t: datetime) -> list[tuple[Any, ...]]:
        with duckdb.connect(store.store.path, read_only=True) as conn:
            frame = prices_as_of(conn, t)
        return sorted(frame.select("security_id", "session", "close").iter_rows())

    before = {t: read(t) for t in times}
    assert (DEAD, date(2021, 6, 1), 26.0) in before[RUN]  # the later revision
    _delete_bars(store, expect=(3, 1), release=REL)
    for t in times:
        assert read(t) == [
            row
            for row in before[t]
            if not (row[0] == DEAD and row[1] in {date(2021, 6, 1), date(2021, 6, 2)})
        ]
    stamps = _rows(store, "SELECT DISTINCT ingested_at FROM prices_daily")
    assert stamps == [(RUN,)]  # the fixture's rows only: nothing written


def test_the_repair_bars_command(store: Settings) -> None:
    app = cli.make_app(settings=lambda: store, clock=lambda: RUN)
    runner = CliRunner()
    base = ["repair-bars", "--security", DEAD, "--from", "2021-06-01", "--to", "2021-06-15"]
    dry = runner.invoke(app, [*base, "--release", REL, "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert dry.output.startswith("would retract 3 bar rows on 2 sessions")
    assert runner.invoke(app, [*base, "--dry-run"]).exit_code == cli.USAGE_ERROR  # no release
    expect = ["--expect-bar-rows", "3", "--expect-action-rows", "1"]
    assert runner.invoke(app, [*base, "--release", REL]).exit_code == cli.USAGE_ERROR
    bad_day = runner.invoke(app, [*base[:-1], "2021-06-05", "--release", REL, *expect])
    assert bad_day.exit_code == cli.USAGE_ERROR
    assert "not an XNYS session" in bad_day.output
    other = runner.invoke(app, [*base, "--release", "other", *expect])
    assert other.exit_code == 1
    assert "repair refused: no open data release named 'other'" in other.output
    assert len(_bars(store)) == 6
    done = runner.invoke(app, [*base, "--release", REL, *expect])
    assert done.exit_code == 0, done.output
    assert done.output.startswith("retracted 3 bar rows")
    assert len(_bars(store)) == 3


VALARIS, VALARIS_NEW = "0000314808", "0000314808:common-shares"


def _titled(sid: str, ticker: str, valid_from: date, class_title: str) -> dict[str, Any]:
    return {**_listing(sid, ticker, valid_from), "class_title": class_title}


@pytest.fixture
def valaris(settings: Settings) -> Settings:
    """#921, the owner's store's facts: Valaris's Class A lists VAL from
    2019-08-01; a 25-NSE filed 2020-09-04 delists it from 2020-09-14 (last
    bar 2020-08-14); a Chapter 11 10-Q on 2020-10-29 writes `VAL*`; the
    post-bankruptcy Common Shares list VAL from 2021-08-03 under their own
    class id, with their own bars."""
    class_a = "Class A Ordinary Shares"
    with open_for_write(settings) as conn:
        init_schema(conn)
        for row in (
            _titled(VALARIS, "VAL", date(2019, 8, 1), class_a),
            _titled(VALARIS, "VAL*", date(2020, 10, 29), class_a),
            _titled(VALARIS_NEW, "VAL", date(2021, 8, 3), "Common Shares"),
        ):
            insert_row(conn, "listings", row)
        filed = datetime(2020, 9, 4, 20, tzinfo=UTC)
        insert_row(
            conn,
            "delistings",
            {
                "security_id": VALARIS,
                "form": "25-NSE",
                "class_title": class_a,
                "exchange": "NYSE",
                "filed_at": filed,
                "effective_on": date(2020, 9, 14),
                "known_at": filed,
                "ingested_at": RUN,
                "source": "edgar",
                "provenance": "filing",
            },
        )
        for sid, session in (
            (VALARIS, date(2019, 8, 1)),
            (VALARIS, date(2020, 8, 14)),
            (VALARIS_NEW, date(2021, 8, 3)),
            (VALARIS_NEW, date(2024, 3, 1)),
            (VALARIS_NEW, date(2026, 10, 2)),
        ):
            insert_row(conn, "prices_daily", _bar(sid, session))
    return settings


def test_a_footnoted_row_after_a_form_25_leaves_both_valaris_lines_alone(
    valaris: Settings,
) -> None:
    # #921 acceptance: the post-bankruptcy bars stay on the new class and the
    # pre-bankruptcy bars on the old one; the repair proposes nothing.
    result = repair_resolution(valaris, clock=lambda: RUN, dry_run=True)
    assert (result.bar_rows, result.action_rows) == (0, 0)
    assert result.found.securities == ()
    with duckdb.connect(valaris.store.path, read_only=True) as conn:
        resolver = store_resolver(conn, RUN, valaris)
    assert resolver.resolve("VAL", date(2020, 8, 14)) == VALARIS
    assert resolver.resolve("VAL", date(2020, 12, 1)) is None
    for session in (date(2021, 8, 3), date(2024, 3, 1), date(2026, 10, 2)):
        assert resolver.resolve("VAL", session) == VALARIS_NEW, session


MIMEDX = "0001376339"


@pytest.fixture
def mimedx(settings: Settings) -> Settings:
    """#943, the issue's facts: MiMedx lists MDXG; Nasdaq delists it from
    2019-03-08 (Form 25 filed 2019-02-26, last Nasdaq bar 2018-11-07), it
    trades OTC with no Alpaca bars and relists in November 2020 under the
    same id and ticker, with bars to 2026."""
    with open_for_write(settings) as conn:
        init_schema(conn)
        for row in (
            _listing(MIMEDX, "MDXG", date(2016, 3, 1)),
            _listing(MIMEDX, "MDXG", date(2020, 11, 4)),
        ):
            insert_row(conn, "listings", row)
        filed = datetime(2019, 2, 26, 21, tzinfo=UTC)
        insert_row(
            conn,
            "delistings",
            {
                "security_id": MIMEDX,
                "form": "25-NSE",
                "class_title": "Common Stock",
                "exchange": "NYSE",
                "filed_at": filed,
                "effective_on": date(2019, 3, 8),
                "known_at": filed,
                "ingested_at": RUN,
                "source": "edgar",
                "provenance": "filing",
            },
        )
        for session in (date(2016, 3, 1), date(2018, 11, 7), date(2020, 11, 4), date(2026, 10, 2)):
            insert_row(conn, "prices_daily", _bar(MIMEDX, session))
    return settings


def test_the_long_gap_relisting_loses_its_later_bars_by_default(mimedx: Settings) -> None:
    # #943: the #847 accepted cost, as the owner's dry run shows it.
    result = repair_resolution(mimedx, clock=lambda: RUN, dry_run=True)
    assert result.found.securities == (MIMEDX,)
    assert sorted(day for _, day in result.found.bars) == [date(2020, 11, 4), date(2026, 10, 2)]


def test_an_accepted_relisting_keeps_every_bar(mimedx: Settings) -> None:
    # #943 acceptance: with the owner's `ALPACA__ACCEPTED_RELISTINGS` line
    # the dry run proposes nothing on MiMedx.
    accepted = mimedx.model_copy(
        update={"alpaca": mimedx.alpaca.model_copy(update={"accepted_relistings": [MIMEDX]})}
    )
    result = repair_resolution(accepted, clock=lambda: RUN, dry_run=True)
    assert (result.bar_rows, result.action_rows) == (0, 0)
    assert result.found.securities == ()


SEAGATE = "0001137789"


@pytest.fixture
def seagate(settings: Settings) -> Settings:
    """#943, the owner's store's facts: Seagate's untitled snapshot row
    lists STX from 2002-10-11 and cover pages from 2019-11-01, 2021-06-01
    and 2021-08-06; a 25-NSE filed 2010-07-02 (effective 07-12, the
    Cayman->Ireland move) and one filed 2021-05-18 (effective 05-28, the
    redomicile); bars from 2016-01-04 with a hole from 2016-01-29 to
    2019-10-31, then to 2026."""
    title = "Ordinary Shares, par value $0.00001 per share"
    with open_for_write(settings) as conn:
        init_schema(conn)
        rows = [
            {**_listing(SEAGATE, "STX", date(2002, 10, 11)), "class_title": None},
            *(
                {**_listing(SEAGATE, "STX", day), "class_title": title}
                for day in (date(2019, 11, 1), date(2021, 6, 1), date(2021, 8, 6))
            ),
        ]
        for row in rows:
            insert_row(conn, "listings", {**row, "exchange": "NASDAQ"})
        for filed, effective, cls in (
            (datetime(2010, 7, 2, 20, 8, tzinfo=UTC), date(2010, 7, 12), "Common Stock"),
            (
                datetime(2021, 5, 18, 20, 27, tzinfo=UTC),
                date(2021, 5, 28),
                "Seagate Technology PLC Ordinary Shares",
            ),
        ):
            insert_row(
                conn,
                "delistings",
                {
                    "security_id": SEAGATE,
                    "form": "25-NSE",
                    "class_title": cls,
                    "exchange": "NASDAQ",
                    "filed_at": filed,
                    "effective_on": effective,
                    "known_at": filed,
                    "ingested_at": RUN,
                    "source": "edgar",
                    "provenance": "filing",
                },
            )
        for session in (
            date(2016, 1, 4),
            date(2016, 1, 29),
            date(2019, 11, 1),
            date(2021, 5, 28),
            date(2021, 6, 1),
            date(2026, 10, 2),
        ):
            insert_row(conn, "prices_daily", _bar(SEAGATE, session))
        insert_row(conn, "corporate_actions", _dividend(SEAGATE, date(2024, 3, 26)))
    return settings


def test_a_live_name_with_a_bar_hole_keeps_every_bar(seagate: Settings) -> None:
    # #943 acceptance: the repair proposes nothing on Seagate.
    result = repair_resolution(seagate, clock=lambda: RUN, dry_run=True)
    assert (result.bar_rows, result.action_rows) == (0, 0)
    assert result.found.securities == ()


GRINDROD = "0001725293"
GRIN_FILED = datetime(2024, 8, 16, 6, 40, tzinfo=UTC)
GRIN_EFFECTIVE = date(2024, 8, 26)
#: Grindrod's own last bars, then an ETF's GRIN bars stored on it before its
#: Form 25 reached the store (#4100: 14.20, then 25.45 from 2025-06-26).
GRIN_OWN = (date(2024, 8, 22), date(2024, 8, 23))
GRIN_REUSED = (date(2025, 6, 26), date(2025, 8, 29), date(2026, 12, 4))
RUN_4100 = datetime(2026, 12, 5, 18, tzinfo=UTC)


@pytest.fixture
def grindrod(settings: Settings) -> Settings:
    """#4100, GRIN-shaped: Grindrod lists GRIN on NASDAQ from 2020-06-05; its
    Form 25 (filed 2024-08-16, effective 08-26) ends it; nobody in the master
    lists GRIN after (the new holder, an ETF, files no cover page). The
    ETF's bars sit on Grindrod's id: they were stored before the Form 25
    reached the store."""
    with open_for_write(settings) as conn:
        init_schema(conn)
        first = {**_listing(GRINDROD, "GRIN", date(2020, 6, 5)), "exchange": "NASDAQ"}
        insert_row(conn, "listings", first)
        insert_row(
            conn,
            "delistings",
            {
                "security_id": GRINDROD,
                "form": "25",
                "class_title": "Common Stock",
                "exchange": "NASDAQ",
                "filed_at": GRIN_FILED,
                "effective_on": GRIN_EFFECTIVE,
                "known_at": GRIN_FILED,
                "ingested_at": RUN_4100,
                "source": "edgar",
                "provenance": "filing",
            },
        )
        for session in GRIN_OWN:
            insert_row(conn, "prices_daily", _bar(GRINDROD, session, close=14.2))
        for session in GRIN_REUSED:
            reused = _bar(GRINDROD, session, close=25.45)
            insert_row(conn, "prices_daily", {**reused, "ingested_at": RUN_4100})
    return settings


def test_a_reused_tickers_bars_never_resolve_to_the_delisted_line(grindrod: Settings) -> None:
    # #4100: once its Form 25 is in the store, the ingest gives GRIN after
    # the effective day to nobody (rule 7, the listing being the span's last
    # row), however long the ETF trades it; the repair finds the stored bars.
    with duckdb.connect(grindrod.store.path, read_only=True) as conn:
        resolver = store_resolver(conn, RUN_4100, grindrod)
    assert resolver.resolve("GRIN", GRIN_OWN[-1]) == GRINDROD
    assert resolver.resolve("GRIN", GRIN_EFFECTIVE) is None
    for session in GRIN_REUSED:
        assert resolver.resolve("GRIN", session) is None, session
        assert not resolver.holds(GRINDROD, session)
    result = repair_resolution(grindrod, clock=lambda: RUN_4100, dry_run=True)
    assert sorted(day for _, day in result.found.bars) == list(GRIN_REUSED)


def test_the_delisting_cut_never_moves_an_earlier_mapping(grindrod: Settings) -> None:
    # No look-ahead (#4100): a run before the Form 25 was filed cannot see
    # it, and every session before the effective day keeps its mapping at
    # every run, before and after the filing is known.
    before = GRIN_FILED - timedelta(seconds=1)
    with duckdb.connect(grindrod.store.path, read_only=True) as conn:
        unknown = store_resolver(conn, before, grindrod)
        known = store_resolver(conn, RUN_4100, grindrod)
    assert unknown.resolve("GRIN", GRIN_REUSED[0]) == GRINDROD  # the filing not yet known
    day = date(2024, 6, 3)
    while day < GRIN_EFFECTIVE:
        assert unknown.resolve("GRIN", day) == known.resolve("GRIN", day) == GRINDROD, day
        day = next_session(day)


def test_repair_bars_retracts_the_reused_stretch_and_keeps_the_evidence(
    grindrod: Settings,
) -> None:
    # #4100 data step (ADR 0029, #3275): `repair-bars` over the flagged
    # sessions moves the ETF's bars to `retracted_rows`, keeps Grindrod's
    # own, and the line ends at its own last bar again.
    _open_release(grindrod)
    first, last = GRIN_REUSED[0], GRIN_REUSED[-1]
    dry = repair.delete_bars(
        grindrod, security_id=GRINDROD, sessions_from=first, sessions_to=last, dry_run=True
    )
    assert (dry.bar_rows, dry.action_rows) == (3, 0)
    repair.delete_bars(
        grindrod,
        security_id=GRINDROD,
        sessions_from=first,
        sessions_to=last,
        clock=lambda: RUN_4100,
        expect=(3, 0),
        release=REL,
    )
    assert [(sid, day) for sid, day, _, _ in _bars(grindrod)] == [
        (GRINDROD, day) for day in GRIN_OWN
    ]
    assert _rows(
        grindrod, "SELECT count(*) FROM retracted_rows WHERE table_name = 'prices_daily'"
    ) == [(3,)]
    with duckdb.connect(grindrod.store.path, read_only=True) as conn:
        ends = listing_ends_as_of(conn, RUN_4100, grindrod)
    assert ends["end_session"].to_list() == [GRIN_OWN[-1]]


META, REUSER = "0001326801", "0000000099"
COVER = date(2019, 7, 24)


def _security(sid: str, known: datetime, name: str) -> dict[str, Any]:
    return {
        "security_id": sid,
        "cik": sid,
        "name": name,
        "benchmark": False,
        "known_at": known,
        "ingested_at": RUN,
        "source": "edgar",
        "provenance": "filing",
    }


def _split(sid: str, ex_date: date) -> dict[str, Any]:
    return {**_dividend(sid, ex_date), "action_type": "split", "ratio_or_amount": 2.0}


def _without_lead(settings: Settings) -> Settings:
    alpaca = settings.alpaca.model_copy(update={"first_span_lead": False})
    return settings.model_copy(update={"alpaca": alpaca})


@pytest.fixture
def led(settings: Settings) -> Settings:
    """#974, META-shaped: Facebook's first filing is accepted 2012-02-01 and
    its first cover page naming FB on 2019-07-24; a later securities
    revision (a rename) is stamped at an ingest clock in 2024. Bars from
    2017 and a split ex 2017-06-01 were stored under the first-span lead."""
    with open_for_write(settings) as conn:
        init_schema(conn)
        insert_row(conn, "securities", _security(META, datetime(2012, 2, 1, 21, tzinfo=UTC), "FB"))
        insert_row(conn, "securities", _security(META, datetime(2024, 1, 5, tzinfo=UTC), "Meta"))
        insert_row(conn, "listings", _listing(META, "FB", COVER))
        for session in (date(2017, 5, 31), date(2018, 7, 2), COVER):
            insert_row(conn, "prices_daily", _bar(META, session))
        insert_row(conn, "corporate_actions", _split(META, date(2017, 6, 1)))
    return settings


def test_the_repair_keeps_lead_bars_and_a_lead_window_split(led: Settings) -> None:
    # The floor is the earliest securities row's session (2012-02-01), not
    # the 2024 revision's, which would leave no lead window at all.
    result = repair_resolution(led, clock=lambda: RUN, dry_run=True)
    assert (result.bar_rows, result.action_rows) == (0, 0)
    with duckdb.connect(led.store.path, read_only=True) as conn:
        resolver = store_resolver(conn, RUN, led)
    assert resolver.lead("FB", date(2012, 2, 1)) == META
    assert resolver.lead("FB", date(2012, 1, 31)) is None
    assert resolver.report.first_span_leads == 1


def test_the_floor_is_the_earliest_securities_row_known_at_the_run(led: Settings) -> None:
    earlier = datetime(2011, 12, 29, 22, tzinfo=UTC)  # its New York day, as `store.master`
    with open_for_write(led) as conn:
        insert_row(conn, "securities", _security(META, earlier, "early") | {"ingested_at": RUN})
    with duckdb.connect(led.store.path, read_only=True) as conn:
        resolver = store_resolver(conn, RUN, led)
    assert resolver.lead("FB", date(2011, 12, 29)) == META
    assert resolver.lead("FB", date(2011, 12, 28)) is None


def test_a_retraction_never_moves_the_first_session(led: Settings) -> None:
    """#1408 (owner decision 5 on #987 item 1): the floor skips retracted rows,
    but `retraction(row, at)` always stamps after the row it withdraws, so on
    rows the code writes the floor stays the withdrawn row's session, through a
    retraction and a later restore (the amendment's "changes nothing today")."""
    sid = "0000000999"
    live = _security(sid, datetime(2011, 12, 29, 22, tzinfo=UTC), "wrong")
    withdrawn = retraction(live, datetime(2012, 2, 1, 22, tzinfo=UTC))
    restored = _security(sid, datetime(2012, 3, 1, 22, tzinfo=UTC), "right")
    with open_for_write(led) as conn:
        for row in (live, withdrawn, restored):
            insert_row(conn, "securities", row)
    with duckdb.connect(led.store.path, read_only=True) as conn:
        assert repair.first_sessions(conn, RUN, led)[sid] == date(2011, 12, 29)


def test_the_switch_off_lists_the_lead_bars_and_split(led: Settings) -> None:
    result = repair_resolution(_without_lead(led), clock=lambda: RUN, dry_run=True)
    assert sorted(result.found.bars) == [(META, date(2017, 5, 31)), (META, date(2018, 7, 2))]
    assert sorted(result.found.actions) == [(META, date(2017, 6, 1))]


def test_a_bar_under_a_refused_lead_is_listed(led: Settings) -> None:
    with open_for_write(led) as conn:
        insert_row(conn, "listings", _listing(REUSER, "FB", date(2016, 3, 1)))
        insert_row(conn, "listings", _listing(REUSER, "OTHR", date(2018, 1, 2)))
    result = repair_resolution(led, clock=lambda: RUN, dry_run=True)
    assert sorted(result.found.bars) == [(META, date(2017, 5, 31)), (META, date(2018, 7, 2))]
    assert sorted(result.found.actions) == [(META, date(2017, 6, 1))]


def test_a_known_at_before_the_calendar_maps_to_its_first_session(led: Settings) -> None:
    # code-review on #983: calendar.start (1990-01-01) is a holiday, before
    # the first session; a floor from that day must not raise.
    early = datetime(1989, 6, 1, 21, tzinfo=UTC)
    with open_for_write(led) as conn:
        insert_row(conn, "securities", _security(REUSER, early, "early filer"))
    with duckdb.connect(led.store.path, read_only=True) as conn:
        sessions = repair.first_sessions(conn, RUN, led)
        resolver = store_resolver(conn, RUN, led)
    assert sessions[REUSER] == date(1990, 1, 2)
    assert sessions[META] == date(2012, 2, 1)
    assert resolver.lead("FB", date(2012, 2, 1)) == META


# --- rule 8 (#1314 item 2): a span ends when another issuer takes its ticker ---

TOPW, LATER_HOLDER = "0000000011", "0000000022"
TAKEN = date(2020, 6, 1)  # the later holder's first cover page naming TOPW (D)


@pytest.fixture
def handed(settings: Settings) -> Settings:
    """TOPW trades to 2020-04-01 (its last traded bar, L) and keeps the
    ticker on paper until another company's TOPW row of 2020-06-01. A
    zero-volume placeholder sits on it after L, a traded bar known only
    after the run, and a bar of another source."""
    with open_for_write(settings) as conn:
        init_schema(conn)
        for row in (
            _listing(TOPW, "TOPW", date(2020, 1, 2)),
            _listing(LATER_HOLDER, "TOPW", TAKEN),
        ):
            insert_row(conn, "listings", row)
        placeholder = {**_bar(TOPW, date(2020, 5, 28)), "volume": 0}
        for row in (
            _bar(TOPW, date(2020, 3, 31)),
            _bar(TOPW, date(2020, 4, 1)),
            placeholder,
            {
                **_bar(TOPW, date(2020, 5, 20), known=datetime(2026, 10, 5, tzinfo=UTC)),
                "ingested_at": datetime(2026, 10, 5, tzinfo=UTC),
            },
            _bar(TOPW, date(2020, 5, 21), source="fixture"),
        ):
            insert_row(conn, "prices_daily", row)
    return settings


def test_rule_8_reads_the_last_traded_alpaca_bar_known_at_the_run(handed: Settings) -> None:
    with duckdb.connect(handed.store.path, read_only=True) as conn:
        assert repair.last_bar(conn, RUN, TOPW, date(2020, 1, 2), TAKEN) == date(2020, 4, 1)
        resolver = store_resolver(conn, RUN, handed)
    assert [(h.start, h.end) for h in resolver.handovers(TOPW)] == [(date(2020, 4, 2), TAKEN)]
    assert resolver.resolve("TOPW", date(2020, 4, 1)) == TOPW
    assert resolver.resolve("TOPW", date(2020, 5, 28)) is None
    assert resolver.resolve("TOPW", TAKEN) == LATER_HOLDER


def test_f_the_run_row_counts_the_spans_ended(handed: Settings) -> None:
    from tradepartner.adapters.alpaca_prices import AlpacaPriceSource

    with duckdb.connect(handed.store.path, read_only=True) as conn:
        resolver = store_resolver(conn, RUN, handed)
    line = AlpacaPriceSource(resolver, settings=handed).resolution_summary()
    assert "1 spans ended where another issuer took the ticker" in line


def test_f_the_dry_run_lists_s_bars_from_the_hand_over_day(handed: Settings) -> None:
    result = repair_resolution(handed, clock=lambda: RUN, dry_run=True)
    assert result.found.securities == (TOPW,)
    # The placeholder and the bar known only after the run (every stored row is
    # judged, #819); never the other source's.
    assert sorted(day for _, day in result.found.bars) == [date(2020, 5, 20), date(2020, 5, 28)]


def test_rule_8_waits_while_the_contaminated_bars_run_on_to_d(handed: Settings) -> None:
    # The fail-safe before #1314 item 3: S's stored bars run to the session
    # before D, so nothing is cut and nothing is listed.
    with open_for_write(handed) as conn:
        insert_row(conn, "prices_daily", _bar(TOPW, date(2020, 5, 29), close=99.0))
    result = repair_resolution(handed, clock=lambda: RUN, dry_run=True)
    assert result.found.securities == ()
    with duckdb.connect(handed.store.path, read_only=True) as conn:
        assert repair.last_bar(conn, RUN, TOPW, date(2020, 1, 2), TAKEN) == date(2020, 5, 29)
        assert store_resolver(conn, RUN, handed).handovers(TOPW) == ()


# --- repair-dividends (#1613, T186) ---------------------------------------

DUP, PAIR, OTHER = "0000000011", "0000000012", "0000000013"
EX = date(2021, 6, 15)
LATE = date(2021, 7, 15)
KNOWN = session_close(previous_session(EX))


def _cash(
    sid: str,
    action_id: str,
    *,
    ex_date: date = EX,
    amount: float = 0.5,
    known: datetime = KNOWN,
    cancelled: bool = False,
    action_type: str = "dividend",
) -> dict[str, Any]:
    return {
        "security_id": sid,
        "action_type": action_type,
        "ex_date": ex_date,
        "ratio_or_amount": amount,
        "announced_at": None,
        "source_action_id": action_id,
        "cancelled": cancelled,
        "known_at": known,
        "ingested_at": RUN,
        "source": "alpaca",
        "provenance": "action",
    }


def _entry(
    sid: str, verdict: str, *, ex_date: date = EX, amount: float = 0.5, retract: str = "b"
) -> ReviewedGroup:
    return ReviewedGroup(
        security_id=sid,
        ex_date=ex_date,
        amount=amount,
        verdict=verdict,  # type: ignore[arg-type]
        retract_source_action_id=retract if verdict == "duplicate" else "",
        ticker="",
        evidence="test",
    )


#: DUP's pair on EX is one payment stored twice; PAIR's is two payments; DUP's
#: LATE pair is after the `--to` bound used below.
LIST = (
    _entry(DUP, "duplicate"),
    _entry(PAIR, "distinct"),
    _entry(DUP, "duplicate", ex_date=LATE, retract="d"),
)


@pytest.fixture
def dividends(settings: Settings) -> Settings:
    """A duplicate group (DUP a/b on EX), a distinct pair (PAIR a/b), an
    unrelated action (OTHER), a later duplicate group (DUP c/d on LATE), and
    DUP's bars around EX."""
    with open_for_write(settings) as conn:
        init_schema(conn)
        for row in (
            _cash(DUP, "a"),
            _cash(DUP, "b"),
            _cash(PAIR, "a"),
            _cash(PAIR, "b"),
            _cash(OTHER, "a"),
            _cash(DUP, "c", ex_date=LATE),
            _cash(DUP, "d", ex_date=LATE),
        ):
            insert_row(conn, "corporate_actions", row)
        for day in (date(2021, 6, 11), date(2021, 6, 14), EX):
            insert_row(conn, "prices_daily", _bar(DUP, day, close=10.0))
    _open_release(settings)
    return settings


def _retract(settings: Settings, **kwargs: Any) -> repair.DividendsRetracted:
    args: dict[str, Any] = {"reviewed": LIST, "to": EX}
    return repair.retract_dividends(settings, clock=lambda: RUN, **(args | kwargs))


def _actions(settings: Settings) -> list[tuple[Any, ...]]:
    return _rows(
        settings,
        "SELECT security_id, ex_date, source_action_id FROM corporate_actions "
        "ORDER BY security_id, ex_date, source_action_id, known_at",
    )


ALL_ACTIONS = [
    (DUP, EX, "a"),
    (DUP, EX, "b"),
    (DUP, LATE, "c"),
    (DUP, LATE, "d"),
    (PAIR, EX, "a"),
    (PAIR, EX, "b"),
    (OTHER, EX, "a"),
]


def test_a_dividend_dry_run_counts_and_changes_nothing(dividends: Settings) -> None:
    result = _retract(dividends, dry_run=True)
    assert (result.entries, result.identities, result.action_rows) == (2, 1, 1)
    assert (result.deferred, result.already_repaired, result.stale) == (1, 0, ())
    assert result.ex_dates == (EX,)
    assert result.summary() == (
        "would retract 1 duplicate dividend rows of 1 identities on 1 ex-dates "
        f"{EX}..{EX}; entries 2 through {EX}, deferred 1, already repaired 0, stale 0"
    )
    assert _actions(dividends) == ALL_ACTIONS
    assert _rows(dividends, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_the_dividend_repair_deletes_the_retract_identity_only(dividends: Settings) -> None:
    result = _retract(dividends, expect=1, release=REL)
    assert _actions(dividends) == [row for row in ALL_ACTIONS if row != (DUP, EX, "b")]
    [(source, status, mode, rows, message)] = _rows(
        dividends, "SELECT source, status, mode, rows_added, message FROM ingestion_runs"
    )
    assert (source, status, mode, rows) == ("alpaca", REPAIRED, REPAIR, 0)
    assert message == f"{result.summary()}; release {REL}"
    assert message.startswith("retracted 1 duplicate dividend rows")
    with duckdb.connect(dividends.store.path, read_only=True) as conn:
        [ingest] = [i for i in last_ingests(conn, RUN) if i.source == "alpaca"]
    # A repair row is never an ingest (#2125): it is not the latest run at all,
    # so its `repaired` status cannot hide a failed nightly ingest.
    assert ingest.last_ok_finished_at is None
    assert ingest.latest_status is None
    assert ingest.latest_started_at is None


def test_every_entry_without_a_bound(dividends: Settings) -> None:
    result = _retract(dividends, to=None, dry_run=True)
    assert (result.identities, result.deferred, result.ex_dates) == (2, 0, (EX, LATE))


def test_after_the_repair_one_dividend_applies(dividends: Settings) -> None:
    """`adjusted_prices_as_of` applies the payment once after its `known_at`
    and not at all before it, as before the repair."""

    def close_before_ex(t: datetime) -> float:
        with duckdb.connect(dividends.store.path, read_only=True) as conn:
            frame = adjusted_prices_as_of(conn, t, [DUP], include_dividends=True)
        return float(frame.filter(pl.col("session") == date(2021, 6, 11))["close"][0])

    early = session_close(date(2021, 6, 11)) + timedelta(minutes=1)  # before KNOWN
    assert close_before_ex(RUN) == pytest.approx(10.0 * (1 - 0.5 / 10) ** 2)  # twice
    assert close_before_ex(early) == 10.0
    _retract(dividends, expect=1, release=REL)
    assert close_before_ex(RUN) == pytest.approx(10.0 * (1 - 0.5 / 10))  # once
    assert close_before_ex(early) == 10.0  # before the dividend is known: none


def test_the_dividend_repair_refuses_and_deletes_nothing(dividends: Settings) -> None:
    with pytest.raises(ValueError, match="dry run"):
        _retract(dividends, release=REL)
    with pytest.raises(ValueError, match="named data release"):
        _retract(dividends, expect=1)
    with pytest.raises(ValueError, match="not an XNYS session"):
        _retract(dividends, to=date(2021, 6, 12), dry_run=True)
    with pytest.raises(RepairRefused, match="not the expected 2"):
        _retract(dividends, expect=2, release=REL)
    with pytest.raises(RepairRefused, match="named 'other'"):
        _retract(dividends, expect=1, release="other")
    _close_release(dividends)
    with pytest.raises(RepairRefused, match="no release is open"):
        _retract(dividends, expect=1, release=REL)
    assert _actions(dividends) == ALL_ACTIONS
    assert _rows(dividends, "SELECT count(*) FROM ingestion_runs") == [(0,)]


@pytest.mark.parametrize(
    ("row", "why"),
    [
        # the vendor touched the retract identity after the review
        (_cash(DUP, "b", known=RUN - timedelta(days=1)), "has 2 revisions"),
        # the kept identity is gone: deleting b would remove the payment
        (_cash(DUP, "a", known=RUN - timedelta(days=1), cancelled=True), "no other live"),
        # a third identity on the key
        (_cash(DUP, "e"), "2 other live identities"),
    ],
)
def test_a_stale_entry_refuses_the_whole_run(
    dividends: Settings, row: dict[str, Any], why: str
) -> None:
    with open_for_write(dividends) as conn:
        insert_row(conn, "corporate_actions", row)
    before = _actions(dividends)
    dry = _retract(dividends, dry_run=True)
    [line] = dry.stale
    assert why in line and DUP in line
    assert dry.summary().endswith("stale 1")
    with pytest.raises(RepairRefused, match=rf"1 stale list entries(.|\n)*{why}"):
        _retract(dividends, expect=dry.action_rows, release=REL)
    assert _actions(dividends) == before
    assert _rows(dividends, "SELECT count(*) FROM ingestion_runs") == [(0,)]


@pytest.mark.parametrize(
    ("kept", "retracted", "why"),
    [
        # an earlier-known retract row: deleted, the payment leaves reads between the stamps
        ({}, {"known": KNOWN - timedelta(days=1)}, "known at"),
        ({}, {"amount": 0.51}, "not the listed key"),
        ({}, {"ex_date": date(2021, 6, 16)}, "not the listed key"),
        ({"amount": 0.51}, {}, "no other live"),
    ],
)
def test_a_retract_row_that_differs_from_the_kept_row_is_stale(
    settings: Settings, kept: dict[str, Any], retracted: dict[str, Any], why: str
) -> None:
    with open_for_write(settings) as conn:
        init_schema(conn)
        insert_row(conn, "corporate_actions", _cash(DUP, "a", **kept))
        insert_row(conn, "corporate_actions", _cash(DUP, "b", **retracted))
    _open_release(settings)
    dry = repair.retract_dividends(
        settings, clock=lambda: RUN, dry_run=True, reviewed=[_entry(DUP, "duplicate")]
    )
    assert dry.identities == 0
    [line] = dry.stale
    assert why in line
    with pytest.raises(RepairRefused, match="stale"):
        repair.retract_dividends(
            settings, clock=lambda: RUN, expect=0, release=REL, reviewed=[_entry(DUP, "duplicate")]
        )
    assert len(_actions(settings)) == 2


def test_a_second_dividend_run_deletes_nothing_and_counts_already_repaired(
    dividends: Settings,
) -> None:
    _retract(dividends, expect=1, release=REL)
    again = _retract(dividends, dry_run=True)
    assert (again.identities, again.action_rows, again.already_repaired) == (0, 0, 1)
    assert again.stale == ()
    second = _retract(dividends, expect=0, release=REL)
    assert second.already_repaired == 1
    assert len(_actions(dividends)) == len(ALL_ACTIONS) - 1


def test_a_dividend_repair_that_misses_its_count_rolls_back(
    dividends: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = repair._delete_identities
    monkeypatch.setattr(repair, "_delete_identities", lambda *a, **k: real(*a, **k) - 1)
    with pytest.raises(RuntimeError, match="rolled back"):
        _retract(dividends, expect=1, release=REL)
    assert _actions(dividends) == ALL_ACTIONS
    assert _rows(dividends, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_the_repair_dividends_command(dividends: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repair, "reviewed_groups", lambda: LIST)
    app = cli.make_app(settings=lambda: dividends, clock=lambda: RUN)
    runner = CliRunner()
    base = ["repair-dividends", "--release", REL, "--to", str(EX)]
    dry = runner.invoke(app, [*base, "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert dry.output.startswith("would retract 1 duplicate dividend rows")
    assert runner.invoke(app, ["repair-dividends", "--dry-run"]).exit_code == cli.USAGE_ERROR
    assert runner.invoke(app, base).exit_code == cli.USAGE_ERROR  # no count
    bad = runner.invoke(app, [*base[:-1], "2021-06-12", "--dry-run"])
    assert bad.exit_code == cli.USAGE_ERROR
    assert "not an XNYS session" in bad.output
    other = runner.invoke(
        app, ["repair-dividends", "--release", "other", "--expect-action-rows", "1"]
    )
    assert other.exit_code == 1
    assert "repair refused: no open data release named 'other'" in other.output
    assert _actions(dividends) == ALL_ACTIONS
    done = runner.invoke(app, [*base, "--expect-action-rows", "1"])
    assert done.exit_code == 0, done.output
    assert done.output.startswith("retracted 1 duplicate dividend rows")
    assert len(_actions(dividends)) == len(ALL_ACTIONS) - 1


def test_the_command_exits_1_on_a_stale_dry_run(
    dividends: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repair, "reviewed_groups", lambda: LIST)
    with open_for_write(dividends) as conn:
        insert_row(conn, "corporate_actions", _cash(DUP, "e"))
    app = cli.make_app(settings=lambda: dividends, clock=lambda: RUN)
    dry = CliRunner().invoke(app, ["repair-dividends", "--release", REL, "--dry-run"])
    assert dry.exit_code == 1
    assert "stale 1" in dry.output and "2 other live identities" in dry.output


@pytest.mark.parametrize(
    ("entry", "why"),
    [
        # a mistyped retract id: both rows still live on the key
        (_entry(DUP, "duplicate", retract="zz"), "no row and 2 live identities"),
        # a mistyped security: nothing holds the key
        (_entry("0000009999", "duplicate"), "no row and 0 live identities"),
    ],
)
def test_an_absent_retract_id_is_already_repaired_only_beside_one_kept_row(
    dividends: Settings, entry: ReviewedGroup, why: str
) -> None:
    dry = _retract(dividends, reviewed=[entry], dry_run=True)
    assert dry.already_repaired == 0
    [line] = dry.stale
    assert why in line
    with pytest.raises(RepairRefused, match="stale"):
        _retract(dividends, reviewed=[entry], expect=0, release=REL)
    assert _actions(dividends) == ALL_ACTIONS


def test_repair_judges_spinoff_parent_and_child_separately_from_dividend(
    store: Settings,
) -> None:
    ex = date(2021, 6, 15)
    child = "0000000003"
    with open_for_write(store) as conn:
        insert_row(conn, "listings", _listing(child, "CHILD", ex))
        valid = {
            **_dividend(child, ex),
            "action_type": "spinoff",
            "ratio_or_amount": 0.25,
            "source_action_id": LIVE,
            "known_at": session_close(ex),
        }
        bad = {
            **_dividend(DEAD, ex),
            "action_type": "spinoff",
            "ratio_or_amount": 0.25,
            "source_action_id": LIVE,
            "known_at": session_close(ex),
        }
        insert_row(conn, "corporate_actions", valid)
        insert_row(conn, "corporate_actions", bad)
        insert_row(conn, "corporate_actions", _dividend(child, ex))
        insert_row(
            conn,
            "symbol_changes",
            {
                "security_id": child,
                "old_symbol": "OLD",
                "new_symbol": "NEW",
                "old_cusip": "",
                "new_cusip": "",
                "process_date": ex,
                "source_action_id": "rename-1",
                "known_at": session_close(ex),
                "ingested_at": session_close(ex),
                "source": "alpaca",
                "provenance": "action",
            },
        )
        insert_row(
            conn,
            "mergers",
            {
                "security_id": DEAD,
                "kind": "cash",
                "acquirer_security_id": None,
                "acquiree_symbol": "DEAD",
                "acquiree_cusip": "",
                "acquirer_symbol": "",
                "acquirer_cusip": "",
                "share_ratio": None,
                "cash_per_share": 5.0,
                "effective_date": ex,
                "process_date": ex,
                "payable_date": None,
                "source_action_id": "merger-1",
                "known_at": session_close(ex),
                "ingested_at": session_close(ex),
                "source": "alpaca",
                "provenance": "action",
            },
        )
    dry = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert dry.found.spinoffs == {(DEAD, ex): 1}
    assert dry.unjudged_symbol_changes == 1
    assert "1 symbol_changes rows unjudged" in dry.summary()
    assert dry.unjudged_mergers == 1
    assert "1 mergers rows unjudged" in dry.summary()
    assert (child, ex) in dry.found.actions
    assert (child, ex) not in dry.found.spinoffs
    assert dry.action_rows == 3  # one existing bad dividend, one same-day, one spin-off
    repair_resolution(store, clock=lambda: RUN, expect=(dry.bar_rows, dry.action_rows), release=REL)
    assert _rows(
        store,
        "SELECT action_type, security_id FROM corporate_actions "
        "WHERE ex_date='2021-06-15' ORDER BY 1,2",
    ) == [("spinoff", child)]
    assert _rows(store, "SELECT count(*) FROM mergers") == [(1,)]  # never deleted


def test_repair_deletes_only_the_bad_parents_spinoff_of_a_shared_child(
    store: Settings,
) -> None:
    """#1665 review: two parents' spin-offs of one child on one day are judged
    and counted apart; only the one whose parent is not held is deleted."""
    ex = date(2021, 6, 15)
    child = "0000000003"
    with open_for_write(store) as conn:
        insert_row(conn, "listings", _listing(child, "CHILD", ex))
        for parent in (LIVE, DEAD):
            insert_row(
                conn,
                "corporate_actions",
                {
                    **_dividend(child, ex),
                    "action_type": "spinoff",
                    "ratio_or_amount": 0.25,
                    "source_action_id": parent,
                    "known_at": session_close(ex),
                },
            )
    dry = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert dry.found.spinoffs == {(child, ex): 1}
    repair_resolution(store, clock=lambda: RUN, expect=(dry.bar_rows, dry.action_rows), release=REL)
    assert _rows(
        store,
        "SELECT source_action_id FROM corporate_actions WHERE action_type = 'spinoff'",
    ) == [(LIVE,)]
    # The bad parent's row is kept, with the parent named in its rule (T390).
    assert (
        _rows(
            store,
            "SELECT row_values['source_action_id'], rule FROM retracted_rows "
            "WHERE row_values['action_type'] = 'spinoff'",
        )[0][0]
        == DEAD
    )
    assert (
        f"parent {DEAD}"
        in _rows(
            store, "SELECT rule FROM retracted_rows WHERE row_values['action_type'] = 'spinoff'"
        )[0][0]
    )


def _symbol_change(sid: str, old: str, new: str, process: date, known: datetime) -> dict[str, Any]:
    return {
        "security_id": sid,
        "old_symbol": old,
        "new_symbol": new,
        "old_cusip": "714046109",
        "new_cusip": "714046109",
        "process_date": process,
        "source_action_id": f"{old}-{new}",
        "known_at": known,
        "ingested_at": known,
        "source": "alpaca",
        "provenance": "action",
    }


def test_the_store_resolver_follows_a_stored_symbol_change(settings: Settings) -> None:
    """#1696: `store_resolver` reads the `symbol_changes` known at the run,
    so a rename the listings never show (PKI -> RVTY) bounds both spans."""
    pki, rename = "0000031791", date(2023, 5, 16)
    known = session_close(rename)
    with open_for_write(settings) as conn:
        init_schema(conn)
        insert_row(conn, "listings", _listing(pki, "PKI", date(2019, 8, 6)))
        insert_row(conn, "symbol_changes", _symbol_change(pki, "PKI", "RVTY", rename, known))
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        resolver = store_resolver(conn, RUN, settings)
    assert resolver.resolve("RVTY", rename) == pki
    assert resolver.resolve("PKI", rename) is None
    assert resolver.resolve("PKI", previous_session(rename)) == pki
    assert resolver.report.symbol_changes_followed == 1


def test_the_store_resolver_reads_no_changes_before_schema_28(settings: Settings) -> None:
    """#1696 (code-review): a store without the `symbol_changes` table (before
    schema 28, read-only so not migrated) builds its resolver as before."""
    with open_for_write(settings) as conn:
        init_schema(conn)
        insert_row(conn, "listings", _listing("0000031791", "PKI", date(2019, 8, 6)))
        conn.execute("DROP TABLE symbol_changes")
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        resolver = store_resolver(conn, RUN, settings)
    assert resolver.resolve("PKI", date(2024, 6, 3)) == "0000031791"
    assert resolver.report.symbol_changes_followed == 0


# --- T191 (#1682 lever B): the reviewed delete of never-true master rows ---

VZ = "0000732712"
NOTE_TITLE = "2.375% Notes due 2022"
COMMON_KNOWN = datetime(2019, 8, 8, 17, 4, 24, tzinfo=UTC)
NOTE_KNOWN = datetime(2019, 10, 30, 16, 18, 19, tzinfo=UTC)
FORM25_AT = datetime(2020, 6, 15, 20, 43, 22, tzinfo=UTC)
TENQ, FORM25 = "0000732712-19-000063", "0000876661-20-000505"
RETRACTED_AT = datetime(2026, 10, 13, 18, 51, tzinfo=UTC)
DELETE_RUN = datetime(2026, 10, 15, 14, tzinfo=UTC)


def _master_listing(
    ticker: str, valid_from: date, title: str | None, known: datetime, **extra: Any
) -> dict[str, Any]:
    return {
        "security_id": VZ,
        "ticker": ticker,
        "exchange": "NYSE",
        "class_title": title,
        "valid_from": valid_from,
        "known_at": known,
        "ingested_at": extra.pop("ingested_at", RUN),
        "source": "edgar",
        "provenance": extra.pop("provenance", "filing"),
        **extra,
    }


@pytest.fixture
def vz(settings: Settings) -> Settings:
    """Verizon's primary as #1682 found it: the common, the 2.375% note's
    listing (and the #859 retraction stamped at its run), the note's 25-NSE
    on the primary, a snapshot row; a release open."""
    with open_for_write(settings) as conn:
        init_schema(conn)
        insert_row(conn, "securities", _security(VZ, datetime(2015, 2, 23, tzinfo=UTC), "VZ"))
        for row in (
            _master_listing("VZ", date(2019, 8, 8), "Common Stock, par value $0.10", COMMON_KNOWN),
            _master_listing("VZ22A", date(2019, 10, 30), NOTE_TITLE, NOTE_KNOWN),
            _master_listing(
                "VZ22A",
                date(2019, 10, 30),
                NOTE_TITLE,
                RETRACTED_AT,
                ingested_at=RETRACTED_AT,
                retracted=True,
            ),
            _master_listing(
                "VZ",
                date(1994, 1, 21),
                None,
                RETRACTED_AT,
                ingested_at=RETRACTED_AT,
                provenance="snapshot_static",
            ),
        ):
            insert_row(conn, "listings", row)
        insert_row(conn, "delistings", _note_delisting())
    _open_release(settings)
    return settings


def _note_delisting() -> dict[str, Any]:
    return {
        "security_id": VZ,
        "form": "25-NSE",
        "class_title": NOTE_TITLE,
        "exchange": "NYSE",
        "filed_at": FORM25_AT,
        "effective_on": date(2020, 6, 25),
        "known_at": FORM25_AT,
        "ingested_at": RUN,
        "source": "edgar",
        "provenance": "filing",
    }


def _note_manifest() -> list[repair.MasterRowKey]:
    note = {"table": "listings", "security_id": VZ, "exchange": "NYSE", "class_title": NOTE_TITLE}
    note_key = {"ticker": "VZ22A", "valid_from": date(2019, 10, 30)}
    return [
        repair.MasterRowKey(**note, **note_key, known_at=NOTE_KNOWN, accession=TENQ),
        repair.MasterRowKey(**note, **note_key, known_at=RETRACTED_AT, accession=TENQ),
        repair.MasterRowKey(
            table="delistings",
            security_id=VZ,
            exchange="NYSE",
            class_title=NOTE_TITLE,
            form="25-NSE",
            filed_at=FORM25_AT,
            known_at=FORM25_AT,
            accession=FORM25,
        ),
    ]


def _headers(accepted: dict[str, datetime] | None = None, cik: str = VZ) -> repair.HeaderLookup:
    """SGML headers naming `cik`: the 10-Q and the 25-NSE at their true acceptance."""
    stamps = {TENQ: NOTE_KNOWN, FORM25: FORM25_AT, **(accepted or {})}

    def lookup(asked: str, accession: str) -> FilingHeader:
        if asked != cik or accession not in stamps:
            raise ValueError(f"SGML header names no issuer {asked!r}")
        return FilingHeader(asked, accession, "10-Q", 4813, stamps[accession])

    return lookup


def _delete_master(
    settings: Settings,
    manifest: list[repair.MasterRowKey] | None = None,
    *,
    dry_run: bool = False,
    release: str = REL,
    headers: repair.HeaderLookup | None = None,
) -> repair.MasterRowsDeleted:
    opened = repair._read(settings) if dry_run else open_for_write(settings)
    with opened as conn:
        return repair.delete_master_rows(
            conn,
            _note_manifest() if manifest is None else manifest,
            release,
            dry_run=dry_run,
            headers=headers or _headers(),
            clock=lambda: DELETE_RUN,
        )


def _master_rows(settings: Settings) -> list[tuple[Any, ...]]:
    return _rows(
        settings,
        "SELECT 'listings', ticker, known_at FROM listings UNION ALL "
        "SELECT 'delistings', class_title, known_at FROM delistings ORDER BY ALL",
    )


def test_a_master_dry_run_lists_every_row_and_changes_nothing(vz: Settings) -> None:
    before = _master_rows(vz)
    result = _delete_master(vz, dry_run=True)
    assert (result.listings, result.delistings, result.refused) == (2, 1, ())
    assert result.summary() == (
        f"would retract 2 listings and 1 delistings rows of 3 manifest rows; refused 0; "
        f"release {REL}"
    )
    assert [line.split(" known_at")[0] for line in result.found] == [
        f"  listings {VZ} VZ22A NYSE 2019-10-30 {NOTE_TITLE!r}",
        f"  listings {VZ} VZ22A NYSE 2019-10-30 {NOTE_TITLE!r}",
        f"  delistings {VZ} 25-NSE {NOTE_TITLE!r} NYSE {FORM25_AT.isoformat()}",
    ]
    assert _master_rows(vz) == before
    assert _rows(vz, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_the_delete_removes_only_the_manifest_rows_and_records_the_run(vz: Settings) -> None:
    result = _delete_master(vz)
    assert not result.dry_run and result.summary().startswith("retracted 2 listings and 1 ")
    assert _master_rows(vz) == [
        ("listings", "VZ", COMMON_KNOWN),
        ("listings", "VZ", RETRACTED_AT),
    ]
    runs = _rows(vz, "SELECT source, mode, status, message FROM ingestion_runs")
    assert runs == [("edgar", repair.REPAIR, repair.REPAIRED, result.summary())]


@pytest.mark.parametrize(
    ("manifest", "headers", "reason"),
    [
        # The 10-Q was accepted after the row's known_at: later knowledge.
        (
            None,
            _headers({TENQ: NOTE_KNOWN + timedelta(seconds=1)}),
            "was accepted at 2019-10-30T16:18:20+00:00, after the row's known_at",
        ),
        # The filing names another company: not the security's CIK's.
        (None, _headers(cik="0000000001"), f"does not read as CIK {VZ}'s filing"),
        # The retraction stays behind: a key leaves whole or not at all.
        (_note_manifest()[::2], None, "another revision of this key is not in the manifest"),
        # A snapshot row has no filing behind it.
        (
            [
                repair.MasterRowKey(
                    table="listings",
                    security_id=VZ,
                    ticker="VZ",
                    exchange="NYSE",
                    valid_from=date(1994, 1, 21),
                    class_title=None,
                    known_at=RETRACTED_AT,
                    accession=TENQ,
                )
            ],
            None,
            "the stored row is edgar snapshot_static",
        ),
        # A typo'd stamp matches no stored row.
        (
            [dataclasses.replace(_note_manifest()[2], known_at=FORM25_AT + timedelta(hours=4))],
            None,
            "no stored row has this key and known_at",
        ),
    ],
)
def test_a_refused_row_is_listed_and_the_real_run_deletes_nothing(
    vz: Settings,
    manifest: list[repair.MasterRowKey] | None,
    headers: repair.HeaderLookup | None,
    reason: str,
) -> None:
    before = _master_rows(vz)
    dry = _delete_master(vz, manifest, dry_run=True, headers=headers)
    assert dry.refused and all(reason in line for line in dry.refused), dry.refused
    with pytest.raises(RepairRefused, match="nothing retracted"):
        _delete_master(vz, manifest, headers=headers)
    assert _master_rows(vz) == before
    assert _rows(vz, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_a_master_delete_writes_only_inside_the_open_release_of_its_name(vz: Settings) -> None:
    with pytest.raises(ValueError, match="names its data release"):
        _delete_master(vz, release=" ")
    with pytest.raises(RepairRefused, match=f"'other' \\(release {REL!r} is open\\)"):
        _delete_master(vz, release="other")
    _close_release(vz)
    with pytest.raises(RepairRefused, match="no release is open"):
        _delete_master(vz)
    assert len(_master_rows(vz)) == 5
    assert _delete_master(vz, dry_run=True).refused == ()  # a dry run needs no open release


def test_a_deleted_master_row_is_retracted_with_its_manifest_line_as_the_rule(
    vz: Settings,
) -> None:
    _delete_master(vz)
    moved = _rows(
        vz,
        "SELECT table_name, row_values['ticker'], row_values['known_at'], reason, release, rule, "
        "restored_at FROM retracted_rows ORDER BY retraction_id",
    )
    assert len(moved) == 3
    assert {m[0] for m in moved} == {"listings", "delistings"}
    assert all(m[3].startswith("delete-master-rows") and m[4] == REL for m in moved)
    assert all(m[6] is None for m in moved)
    labels = {r.label() for r in _note_manifest()}
    for m in moved:  # the rule names the manifest line (a key's revisions share one rule)
        assert any(label in m[5] for label in labels)
    assert {label for label in labels if any(label in m[5] for m in moved)} == labels
    # Restoring puts the never-true rows back with their original stamps.
    with open_for_write(vz) as conn:
        assert restore(conn, release=REL) == 3
    assert len(_master_rows(vz)) == 5
    assert COMMON_KNOWN in {r[2] for r in _master_rows(vz)}


def test_the_master_delete_issues_no_delete_on_the_fact_tables() -> None:
    source = inspect.getsource(repair.delete_master_rows) + inspect.getsource(
        repair._retract_master_rows
    )
    assert "DELETE FROM" not in source


def _open_paper_window(settings: Settings, started_at: datetime) -> None:
    with open_for_write(settings) as conn:
        insert_row(
            conn,
            "paper_windows",
            {
                "window_id": 1,
                "hypothesis_id": 1,
                "first_rebalance_session": date(2026, 10, 30),
                "account_id": "paper",
                "starting_cash": 100_000.0,
                "starting_equity": 100_000.0,
                "code_version": "test",
                "started_at": started_at,
                "frozen_json": "{}",
                "frozen_sha256": "0" * 64,
                "known_at": started_at,
                "ingested_at": started_at,
            },
        )


def test_an_open_paper_window_that_read_a_row_refuses_the_delete(vz: Settings) -> None:
    # Its started_at is a read instant after every row's known_at.
    _open_paper_window(vz, datetime(2026, 10, 14, 14, tzinfo=UTC))
    dry = _delete_master(vz, dry_run=True)
    assert len(dry.refused) == 3
    assert all("an open paper window (first session 2026-10-14) read it" in r for r in dry.refused)
    with pytest.raises(RepairRefused, match="3 of 3 manifest rows refused"):
        _delete_master(vz)
    assert len(_master_rows(vz)) == 5


def test_a_row_known_inside_an_open_window_is_refused(vz: Settings) -> None:
    # A window started before the retraction's stamp: the retraction row was
    # known inside it (no paper run has read it yet: no instant after it).
    _open_paper_window(vz, datetime(2026, 10, 12, 14, tzinfo=UTC))
    dry = _delete_master(vz, dry_run=True)
    retraction = [r for r in dry.refused if RETRACTED_AT.isoformat() in r]
    assert len(retraction) == 1
    assert "known inside the open paper window (first session 2026-10-12)" in retraction[0]


def test_a_retraction_that_misses_its_count_rolls_the_master_back(
    vz: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repair, "retract", lambda *args, **kwargs: 0)
    with pytest.raises(RuntimeError, match="rolled back"):
        _delete_master(vz)
    assert len(_master_rows(vz)) == 5
    assert _rows(vz, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def _manifest_file(tmp_path: Path, rows: list[str]) -> Path:
    path = tmp_path / "manifest.csv"
    path.write_text("\n".join([",".join(repair.MASTER_MANIFEST_COLUMNS), *rows]) + "\n")
    return path


NOTE_CSV = f"listings,{VZ},VZ22A,NYSE,2019-10-30,,{NOTE_TITLE},,{NOTE_KNOWN.isoformat()},{TENQ}"


def test_the_manifest_reads_both_tables_and_refuses_a_malformed_file(tmp_path: Path) -> None:
    form25 = (
        f"delistings,{VZ},,NYSE,,25-NSE,{NOTE_TITLE},{FORM25_AT.isoformat()},"
        f"{FORM25_AT.isoformat()},{FORM25}"
    )
    assert repair.read_master_manifest(_manifest_file(tmp_path, [NOTE_CSV, form25])) == [
        _note_manifest()[0],
        _note_manifest()[2],
    ]
    for rows, error in (
        ([NOTE_CSV, NOTE_CSV], "line 3: listed twice"),
        ([NOTE_CSV, NOTE_CSV.replace(TENQ, FORM25)], "line 3: listed twice"),
        ([NOTE_CSV.replace("+00:00", "")], "naive"),
        ([NOTE_CSV.replace(",VZ22A,", ",,")], "needs ticker and valid_from"),
        ([form25.replace(",25-NSE,", ",,")], "needs form, class_title and filed_at"),
        ([NOTE_CSV.replace("listings,", "securities,", 1)], "is not one of"),
    ):
        with pytest.raises(ValueError, match=error):
            repair.read_master_manifest(_manifest_file(tmp_path, rows))
    bad = tmp_path / "bad.csv"
    bad.write_text("table,security_id\n")
    with pytest.raises(ValueError, match="the header must be"):
        repair.read_master_manifest(bad)


# --- live successor chains (#821, plan T187b) ------------------------------------

_UNIVERSE_DIR = Path(__file__).resolve().parent / "fixtures" / "universe"


def test_the_dry_run_lists_a_live_successor_chain(tmp_path: Path) -> None:
    """A live chain's dry run lists the pair with its ratio and proposes no
    deletion for it: with rule 9 the hole bars resolve to the successor."""
    from conftest import load_chain_overlay, load_universe_fixtures

    settings = Settings(_env_file=None, store={"path": str(tmp_path / "chains.duckdb")})
    with open_for_write(settings) as conn:
        init_schema(conn)
        load_universe_fixtures(conn, _UNIVERSE_DIR)
        load_chain_overlay(conn)
    result = repair_resolution(settings, clock=lambda: RUN, dry_run=True)
    assert [(chain.predecessor_id, chain.successor_id) for chain in result.chains] == [
        ("0001000010", "0001000011"),
        ("0001000012", "0001000013"),
        ("0001000014", "0001000015"),
    ]
    assert all(chain.ratio is not None and chain.ratio > 0 for chain in result.chains)
    assert any(line.startswith("  chain 0001000010->0001000011: ratio") for line in result.lines())
    assert "0001000010" not in result.found.securities
    assert "0001000011" not in result.found.securities


def test_the_dry_run_lists_no_chain_without_the_overlay(store: Settings) -> None:
    """The store fixture has no successor_chains rows: no chain line."""
    result = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert result.chains == ()


# --- #2957: a reviewed duplicate stays deleted through the next backfill ---


def _alpaca_dup_source(reviewed: Any = None) -> Any:
    """An Alpaca source whose feed again carries DUP's two ids on EX."""
    from tradepartner.adapters.alpaca_prices import AlpacaPriceSource, ListingResolver

    payload = {
        "cash_dividends": [
            {
                "symbol": "DUP",
                "ex_date": EX.isoformat(),
                "process_date": EX.isoformat(),
                "rate": 0.5,
                "id": action_id,
            }
            for action_id in ("a", "b")
        ]
    }
    kwargs: dict[str, Any] = {} if reviewed is None else {"reviewed": reviewed}
    return AlpacaPriceSource(
        ListingResolver([_listing(DUP, "DUP", date(2020, 1, 2))]),
        fetch_actions=lambda symbols, start, end: payload,
        settings=Settings(_env_file=None),  # type: ignore[call-arg]
        **kwargs,
    )


def test_a_reviewed_duplicate_stays_deleted_through_a_backfill(dividends: Settings) -> None:
    from tradepartner.ingest import _add_actions

    _retract(dividends, expect=1, release=REL)
    assert (DUP, EX, "b") not in _actions(dividends)
    source = _alpaca_dup_source(LIST)
    window = (date(2021, 6, 1), date(2021, 6, 30))
    again = source.corporate_actions([DUP], *window)
    assert [a.source_action_id for a in again] == ["a"]
    assert source.last_actions_report is not None
    assert source.last_actions_report.reviewed_duplicates_refused == 1
    assert "1 reviewed duplicate dividend(s) refused" in source.resolution_summary()
    with open_for_write(dividends) as conn:
        _add_actions(conn, again, window, ingested_at=RUN)
    assert (DUP, EX, "b") not in _actions(dividends)
    assert (DUP, EX, "a") in _actions(dividends)


def test_an_unreviewed_or_distinct_pair_is_still_stored() -> None:
    source = _alpaca_dup_source([_entry(DUP, "distinct")])
    got = source.corporate_actions([DUP], date(2021, 6, 1), date(2021, 6, 30))
    assert [a.source_action_id for a in got] == ["a", "b"]
    assert source.last_actions_report is not None
    assert source.last_actions_report.reviewed_duplicates_refused == 0


def test_a_retract_id_alone_in_the_feed_is_kept() -> None:
    """If the feed drops the kept id, the payment is not silently lost."""
    source = _alpaca_dup_source(LIST)
    only_b = {
        "cash_dividends": [
            {
                "symbol": "DUP",
                "ex_date": EX.isoformat(),
                "process_date": EX.isoformat(),
                "rate": 0.5,
                "id": "b",
            }
        ]
    }
    source._fetch_actions = lambda symbols, start, end: only_b
    got = source.corporate_actions([DUP], date(2021, 6, 1), date(2021, 6, 30))
    assert [a.source_action_id for a in got] == ["b"]


WW_OLD, WW_NEW = "0000105319", "0000105319@2025-08-11"
WW_FILED = datetime(2025, 7, 3, 16, 29, tzinfo=UTC)


@pytest.fixture
def ww(settings: Settings) -> Settings:
    """#3056, the owner's store's facts: WW's old common lists WW from
    2019-08-07 and last prints 2025-05-15 (it trades OTC as WGHTQ after
    that); the 25-NSE for the cancelled shares is filed 2025-07-03,
    effective 07-13. The new equity prints under WW from 07-07 and those
    prints sat on the old id; its own id lists WW from 2025-08-11."""
    with open_for_write(settings) as conn:
        init_schema(conn)
        for row in (
            _listing(WW_OLD, "WW", date(2019, 8, 7)),
            _listing(WW_NEW, "WW", date(2025, 8, 11)),
        ):
            insert_row(conn, "listings", row)
        insert_row(
            conn,
            "delistings",
            {
                "security_id": WW_OLD,
                "form": "25-NSE",
                "class_title": "Common Stock",
                "exchange": "NYSE",
                "filed_at": WW_FILED,
                "effective_on": date(2025, 7, 13),
                "known_at": WW_FILED,
                "ingested_at": RUN,
                "source": "edgar",
                "provenance": "filing",
            },
        )
        for sid, session, close in (
            (WW_OLD, date(2025, 5, 14), 0.28),
            (WW_OLD, date(2025, 5, 15), 0.25),
            (WW_OLD, date(2025, 7, 7), 40.0),
            (WW_OLD, date(2025, 7, 11), 39.05),
            (WW_NEW, date(2025, 8, 11), 33.54),
        ):
            insert_row(conn, "prices_daily", _bar(sid, session, close=close))
    return settings


def test_new_equity_prints_before_the_old_form_25_takes_effect_leave_the_old_id(
    ww: Settings,
) -> None:
    # #3056: the old line stopped 05-15, more than the window before its
    # Form 25 was filed, so its span ends 05-16 and the 40.00 prints are
    # no one's (the successor's own row starts 08-11): the dry run lists them.
    result = repair_resolution(ww, clock=lambda: RUN, dry_run=True)
    assert sorted(result.found.bars) == [(WW_OLD, date(2025, 7, 7)), (WW_OLD, date(2025, 7, 11))]
    with duckdb.connect(ww.store.path, read_only=True) as conn:
        resolver = store_resolver(conn, RUN, ww)
    assert resolver.resolve("WW", date(2025, 5, 15)) == WW_OLD
    assert resolver.resolve("WW", date(2025, 7, 7)) is None
    assert resolver.resolve("WW", date(2025, 8, 11)) == WW_NEW


def test_a_line_trading_up_to_its_form_25_keeps_the_effective_day_cut(ww: Settings) -> None:
    # A merger's shape: bars until the day before the filing, so the cut
    # stays on the effective day and nothing moves.
    with open_for_write(ww) as conn:
        insert_row(conn, "prices_daily", _bar(WW_OLD, date(2025, 7, 2), close=0.3))
    with duckdb.connect(ww.store.path, read_only=True) as conn:
        resolver = store_resolver(conn, RUN, ww)
    assert resolver.resolve("WW", date(2025, 7, 11)) == WW_OLD
    assert resolver.resolve("WW", date(2025, 7, 14)) is None


def test_the_stopped_before_filing_cut_reads_only_what_was_known(ww: Settings) -> None:
    # No look-ahead (#3056): nothing is cut before the Form 25 is known, nor
    # before the successor's row is (07-10: the old line keeps the prints);
    # `filed_bars` reads only bars known at `at`, so a late-arriving bar
    # (known after `at`) never decides an earlier run's cut.
    late = datetime(2025, 9, 1, 21, tzinfo=UTC)
    with open_for_write(ww) as conn:
        insert_row(conn, "prices_daily", _bar(WW_OLD, date(2025, 7, 2), close=0.3, known=late))
    with duckdb.connect(ww.store.path, read_only=True) as conn:
        before = store_resolver(conn, WW_FILED - timedelta(seconds=1), ww)
        assert before.holds(WW_OLD, date(2025, 6, 2))
        assert store_resolver(conn, datetime(2025, 7, 10, 21, tzinfo=UTC), ww).holds(
            WW_OLD, date(2025, 7, 7)
        )
        at = datetime(2025, 8, 12, 21, tzinfo=UTC)
        assert repair.filed_bars(conn, at) == {(WW_OLD, date(2025, 7, 3)): date(2025, 5, 15)}
        assert repair.filed_bars(conn, RUN) == {(WW_OLD, date(2025, 7, 3)): date(2025, 7, 2)}
        assert not store_resolver(conn, at, ww).holds(WW_OLD, date(2025, 7, 7))
        assert store_resolver(conn, RUN, ww).holds(WW_OLD, date(2025, 7, 7))


# --- #3265: bars no id receives are refused without the owner's count ---


def test_moved_keys_are_not_orphans(store: Settings) -> None:
    result = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert result.orphan_keys == 0
    assert not any("ORPHAN" in line for line in result.lines())
    assert " 0 orphan bar keys" in result.summary()


def test_an_owner_holding_its_own_bar_is_no_receiver(store: Settings) -> None:
    """#3455: HEIR already holds a bar of its own on 06-01, so no refetch lands
    DEAD's bar there: an orphan. 06-02 (HEIR has none) stays moved."""
    with open_for_write(store) as conn:
        insert_row(conn, "prices_daily", _bar(HEIR, date(2021, 6, 1)))
    result = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert dict(result.orphans) == {(DEAD, date(2021, 6, 1)): 1}


def test_a_stale_owner_bar_does_not_count_as_held(store: Settings) -> None:
    """#3455: an owner's bar that this run retracts is not one that stays."""
    from tradepartner.repair import _holds_bar

    with open_for_write(store) as conn:
        insert_row(conn, "prices_daily", _bar(HEIR, date(2021, 6, 1)))
        day = date(2021, 6, 1)
        assert _holds_bar(conn, ["alpaca_sip"], {})(HEIR, day)
        assert not _holds_bar(conn, ["alpaca_sip"], {(HEIR, day): 1})(HEIR, day)
        assert not _holds_bar(conn, ["alpaca_sip"], {})(HEIR, date(2021, 6, 2))


def test_an_owner_without_a_bar_stays_a_receiver(store: Settings) -> None:
    """#3455: HEIR holds a bar on another session only."""
    with open_for_write(store) as conn:
        insert_row(conn, "prices_daily", _bar(HEIR, date(2021, 6, 4)))
    result = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert result.orphan_keys == 0


def test_an_owner_holding_the_same_bar_covers_the_key(store: Settings) -> None:
    """#3463: HEIR holds DEAD's 06-01 bar itself (the latest revision, close
    26.0, same volume): retracting DEAD's copy loses nothing, so it is no
    orphan; the dry run lists it as a duplicate of HEIR."""
    with open_for_write(store) as conn:
        insert_row(conn, "prices_daily", _bar(HEIR, date(2021, 6, 1), close=26.0))
    result = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert result.orphan_keys == 0
    assert dict(result.duplicates) == {(DEAD, date(2021, 6, 1)): HEIR}
    [line] = [x for x in result.lines() if "DUPLICATE" in x]
    assert line == (
        f"  DUPLICATE {DEAD} (?): 1 bar keys 2021-06-01..2021-06-01 duplicate of {HEIR}"
    )
    assert "1 duplicate bar keys an owner already holds" in result.summary()


def test_a_duplicate_needs_no_orphan_count_to_apply(store: Settings) -> None:
    with open_for_write(store) as conn:
        insert_row(conn, "prices_daily", _bar(HEIR, date(2021, 6, 1), close=26.0))
    result = repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL)
    assert (result.bar_rows, result.orphan_keys, len(result.duplicates)) == (3, 0, 1)
    with open_for_write(store) as conn:
        assert registry.approved_orphans(conn, REL)[0] == 0


def test_a_duplicate_within_the_tolerance_covers_the_key(store: Settings) -> None:
    with open_for_write(store) as conn:
        insert_row(conn, "prices_daily", _bar(HEIR, date(2021, 6, 1), close=26.0 + 1e-6))
    assert repair_resolution(store, clock=lambda: RUN, dry_run=True).orphan_keys == 0
    strict = store.model_copy(
        update={"store": store.store.model_copy(update={"release_move_price_tolerance": 0.0})}
    )
    result = repair_resolution(strict, clock=lambda: RUN, dry_run=True)
    assert dict(result.orphans) == {(DEAD, date(2021, 6, 1)): 1}
    assert not result.duplicates


@pytest.mark.parametrize(
    "change",
    [
        {"close": 25.0},  # DEAD's earlier revision, not its latest
        {"volume": 999},
        {"open": 27.0},
        {"high": 27.0},
        {"low": 25.0},
    ],
)
def test_a_different_bar_stays_an_orphan(store: Settings, change: dict[str, float]) -> None:
    """#3457's rule holds for any other bar: the owner's refetch lands its own."""
    row = {**_bar(HEIR, date(2021, 6, 1), close=26.0), **change}
    with open_for_write(store) as conn:
        insert_row(conn, "prices_daily", row)
    result = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert dict(result.orphans) == {(DEAD, date(2021, 6, 1)): 1}
    assert not result.duplicates


def test_a_dry_run_lists_the_orphans_per_security(orphan_store: Settings) -> None:
    before = _bars(orphan_store)
    result = repair_resolution(orphan_store, clock=lambda: RUN, dry_run=True)
    assert result.orphan_keys == 2
    assert dict(result.orphans) == {(DEAD, date(2021, 6, 1)): 1, (DEAD, date(2021, 6, 2)): 1}
    [line] = [x for x in result.lines() if "ORPHAN" in x]
    assert line == f"  ORPHAN {DEAD} (?): 2 bar keys 2021-06-01..2021-06-02 that no id receives"
    assert "2 orphan bar keys no id receives on 1 securities" in result.summary()
    assert _bars(orphan_store) == before


def test_an_orphan_makes_the_apply_refuse(orphan_store: Settings) -> None:
    before = _bars(orphan_store)
    with pytest.raises(RepairRefused, match="2 bar keys on 1 securities are received by no id"):
        repair_resolution(orphan_store, clock=lambda: RUN, expect=(3, 1), release=REL)
    assert _bars(orphan_store) == before
    assert _rows(orphan_store, "SELECT count(*) FROM ingestion_runs") == [(0,)]


@pytest.mark.parametrize("count", [0, 1, 3])
def test_a_wrong_orphan_count_refuses(orphan_store: Settings, count: int) -> None:
    before = _bars(orphan_store)
    with pytest.raises(RepairRefused, match="--allow-orphans"):
        repair_resolution(
            orphan_store, clock=lambda: RUN, expect=(3, 1), release=REL, allow_orphans=count
        )
    assert _bars(orphan_store) == before


def test_the_exact_orphan_count_lets_the_apply_through(orphan_store: Settings) -> None:
    result = repair_resolution(
        orphan_store, clock=lambda: RUN, expect=(3, 1), release=REL, allow_orphans=2
    )
    assert (result.bar_rows, result.orphan_keys) == (3, 2)
    assert (DEAD, date(2021, 6, 1)) not in {(r[0], r[1]) for r in _bars(orphan_store)}


def test_the_apply_records_the_approved_orphan_keys_against_the_release(
    orphan_store: Settings,
) -> None:
    from tradepartner.store import registry

    repair_resolution(orphan_store, clock=lambda: RUN, expect=(3, 1), release=REL, allow_orphans=2)
    with open_for_write(orphan_store) as conn:
        count, keys = registry.approved_orphans(conn, REL)
    assert count == 2 and {sid for sid, _ in keys} == {DEAD} and len(keys) == 2


def test_an_orphan_count_with_no_orphans_refuses(store: Settings) -> None:
    before = _bars(store)
    with pytest.raises(RepairRefused, match="--allow-orphans"):
        repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL, allow_orphans=2)
    assert _bars(store) == before


def test_orphans_are_judged_as_of_the_run_not_later_listings(orphan_store: Settings) -> None:
    # No look-ahead: a listing known after the run (HEIR, known 2021-06-01 21:00)
    # does not turn an earlier run's orphans into moved keys.
    early = datetime(2021, 5, 31, 22, tzinfo=UTC)
    with open_for_write(orphan_store) as conn:
        insert_row(conn, "listings", _listing(HEIR, "GONE", date(2021, 6, 1)))
    result = repair_resolution(orphan_store, clock=lambda: early, dry_run=True)
    assert result.bar_rows == 3
    assert result.orphan_keys == 2


def test_the_orphan_line_reads_the_latest_name_known_at_the_run(orphan_store: Settings) -> None:
    # #3270 (1): the display-name query is as-of the run, not the newest row.
    with open_for_write(orphan_store) as conn:
        insert_row(
            conn, "securities", _security(DEAD, datetime(2019, 1, 2, 21, tzinfo=UTC), "Old Name")
        )
        insert_row(
            conn,
            "securities",
            _security(DEAD, datetime(2027, 1, 4, 21, tzinfo=UTC), "Later Name")
            | {"ingested_at": datetime(2027, 1, 5, tzinfo=UTC)},
        )
    result = repair_resolution(orphan_store, clock=lambda: RUN, dry_run=True)
    [line] = [x for x in result.lines() if "ORPHAN" in x]
    assert line == (
        f"  ORPHAN {DEAD} (Old Name): 2 bar keys 2021-06-01..2021-06-02 that no id receives"
    )


def test_the_orphan_line_ignores_a_retracted_securities_name(orphan_store: Settings) -> None:
    # #3270 (1): a retracted row's name is not the id's display name.
    with open_for_write(orphan_store) as conn:
        insert_row(
            conn, "securities", _security(DEAD, datetime(2019, 1, 2, 21, tzinfo=UTC), "Old Name")
        )
        insert_row(
            conn,
            "securities",
            {
                **_security(DEAD, datetime(2021, 5, 1, 21, tzinfo=UTC), "Withdrawn Name"),
                "retracted": True,
            },
        )
    result = repair_resolution(orphan_store, clock=lambda: RUN, dry_run=True)
    [line] = [x for x in result.lines() if "ORPHAN" in x]
    assert line == (
        f"  ORPHAN {DEAD} (Old Name): 2 bar keys 2021-06-01..2021-06-02 that no id receives"
    )


def test_the_command_refuses_allow_orphans_with_a_dry_run(orphan_store: Settings) -> None:
    # #3270 (2): a dry run must not silently accept the count it never checks.
    app = cli.make_app(settings=lambda: orphan_store, clock=lambda: RUN)
    before = _bars(orphan_store)
    result = CliRunner().invoke(app, ["repair-resolution", "--dry-run", "--allow-orphans", "2"])
    assert result.exit_code == cli.USAGE_ERROR
    assert "--allow-orphans" in result.output and "--dry-run" in result.output
    assert _bars(orphan_store) == before


def test_the_command_refuses_a_negative_allow_orphans(orphan_store: Settings) -> None:
    # #3270 (3): a negative count is a usage error, not a refusal after the read.
    app = cli.make_app(settings=lambda: orphan_store, clock=lambda: RUN)
    before = _bars(orphan_store)
    expect = ["--expect-bar-rows", "3", "--expect-action-rows", "1", "--release", REL]
    result = CliRunner().invoke(app, ["repair-resolution", *expect, "--allow-orphans=-1"])
    assert result.exit_code == cli.USAGE_ERROR
    assert "--allow-orphans" in result.output
    assert _bars(orphan_store) == before


def test_the_command_refuses_orphans_until_the_count_is_passed(orphan_store: Settings) -> None:
    app = cli.make_app(settings=lambda: orphan_store, clock=lambda: RUN)
    runner = CliRunner()
    dry = runner.invoke(app, ["repair-resolution", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert f"  ORPHAN {DEAD} (?): 2 bar keys" in dry.output
    expect = ["--expect-bar-rows", "3", "--expect-action-rows", "1", "--release", REL]
    refused = runner.invoke(app, ["repair-resolution", *expect])
    assert refused.exit_code == 1
    assert "received by no id" in refused.output
    assert len(_bars(orphan_store)) == 6
    done = runner.invoke(app, ["repair-resolution", *expect, "--allow-orphans", "2"])
    assert done.exit_code == 0, done.output
    assert len(_bars(orphan_store)) == 3


def test_a_retracted_class_id_is_moved_only_by_its_own_ticker(orphan_store: Settings) -> None:
    # quant-auditor on #3266: the id's own retracted listing row names its ticker;
    # a live sibling class on another ticker must not make it "moved".
    base, cls, sib = "0000000088", "0000000088:class-a", "0000000088:class-b"
    with open_for_write(orphan_store) as conn:
        insert_row(conn, "listings", _listing(base, "GONE", date(2021, 6, 1)))
        insert_row(conn, "listings", _listing(sib, "SIBL", date(2019, 1, 2)))
        insert_row(conn, "listings", _listing(cls, "ZZZZ", date(2019, 1, 2)))
        insert_row(conn, "listings", _listing("0000000089:class-a", "GONE", date(2019, 1, 2)))
        insert_row(conn, "prices_daily", _bar(cls, date(2021, 6, 1)))
        insert_row(conn, "prices_daily", _bar("0000000089:class-a", date(2021, 6, 1)))
    with open_for_write(orphan_store) as conn:
        conn.execute("UPDATE listings SET retracted = true WHERE security_id = ?", [cls])
        conn.execute(
            "UPDATE listings SET retracted = true WHERE security_id = ?", ["0000000089:class-a"]
        )
    result = repair_resolution(orphan_store, clock=lambda: RUN, dry_run=True)
    assert ("0000000089:class-a", date(2021, 6, 1)) in result.found.bars
    assert (cls, date(2021, 6, 1)) in result.orphans  # ZZZZ: nobody receives it
    assert ("0000000089:class-a", date(2021, 6, 1)) not in result.orphans  # GONE: base/heir


def test_a_retracted_class_id_whose_same_cik_lists_its_ticker_is_moved(
    orphan_store: Settings,
) -> None:
    # quant-auditor on #3266 (follow-up #3270): the P&G shape on its own CIK --
    # a retracted `:common-stock` id whose plain-CIK base still lists its ticker.
    base, cls = "0000000088", "0000000088:common-stock"
    with open_for_write(orphan_store) as conn:
        insert_row(conn, "listings", _listing(base, "PG", date(2019, 1, 2)))
        insert_row(conn, "listings", _listing(cls, "PG", date(2019, 1, 2)))
        insert_row(conn, "prices_daily", _bar(cls, date(2021, 6, 1)))
    with open_for_write(orphan_store) as conn:
        conn.execute("UPDATE listings SET retracted = true WHERE security_id = ?", [cls])
    result = repair_resolution(orphan_store, clock=lambda: RUN, dry_run=True)
    assert (cls, date(2021, 6, 1)) in result.found.bars
    assert (cls, date(2021, 6, 1)) not in result.orphans  # PG: the same CIK's base id


# --- #3290: the orphan test reads the id's own former ticker ---


def _swap_common_row(settings: Settings, ticker: str, valid_from: date) -> None:
    """Retract DEAD's GONE row and leave only a live `ticker` row, the shape
    master-retract plus an EDGAR write leaves (a warrant row, a lowercase
    ticker): the id's common ticker is now a retracted row."""
    with open_for_write(settings) as conn:
        common = _listing(DEAD, "GONE", date(2019, 1, 2))
        insert_row(conn, "listings", retraction(common, datetime(2021, 5, 1, 22, tzinfo=UTC)))
        insert_row(
            conn,
            "listings",
            {**_listing(DEAD, ticker, valid_from), "class_title": "Warrants"}
            if ticker.endswith("WW")
            else _listing(DEAD, ticker, valid_from),
        )


@pytest.mark.parametrize(("ticker", "valid_from"), [("GONEWW", date(2020, 1, 2)), ("gone", None)])
def test_a_leftover_warrant_or_lowercase_row_does_not_hide_the_receiver(
    store: Settings, ticker: str, valid_from: date | None
) -> None:
    # The common row is retracted and the live row is a warrant or a raw
    # lowercase ticker: the bars' receiver (HEIR, under GONE) is still found.
    _swap_common_row(store, ticker, valid_from or date(2021, 5, 1))
    result = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    # HEIR lists GONE from 06-01: those keys are moved; a warrant row's class
    # leaves the 05-27 bar (before HEIR) with no receiver.
    assert (DEAD, date(2021, 6, 1)) not in result.orphans
    assert (DEAD, date(2021, 6, 2)) not in result.orphans


def test_held_tickers_normalise_case_and_include_the_ids_retracted_rows(store: Settings) -> None:
    _swap_common_row(store, "gone", date(2021, 5, 1))
    with duckdb.connect(store.store.path, read_only=True) as conn:
        held = repair._held_tickers(conn, RUN)
    assert held(DEAD, date(2021, 6, 1)) == ["GONE"]


def test_a_retracted_row_still_leaves_a_genuine_orphan(orphan_store: Settings) -> None:
    # No id lists GONE from the bars' days: retracting DEAD's own row and
    # adding a warrant row must not make its bars look received.
    _swap_common_row(orphan_store, "GONEWW", date(2020, 1, 2))
    result = repair_resolution(orphan_store, clock=lambda: RUN, dry_run=True)
    assert {(DEAD, date(2021, 6, 1)), (DEAD, date(2021, 6, 2))} <= set(result.orphans)


def test_a_renamed_away_ticker_does_not_hide_a_genuine_orphan(orphan_store: Settings) -> None:
    # DEAD's GONE row was retracted and its own class later lists NEW; another
    # id reusing GONE does not receive DEAD's bars (quant-auditor, #3295).
    with open_for_write(orphan_store) as conn:
        common = _listing(DEAD, "GONE", date(2019, 1, 2))
        insert_row(conn, "listings", retraction(common, datetime(2021, 5, 1, 22, tzinfo=UTC)))
        insert_row(conn, "listings", _listing(DEAD, "NEWT", date(2020, 1, 2)))
        insert_row(conn, "listings", _listing(HEIR, "GONE", date(2021, 6, 1)))
    result = repair_resolution(orphan_store, clock=lambda: RUN, dry_run=True)
    assert result.orphan_keys == 2


# --- T390 (#3275, ADR 0029): the four repairs retract instead of delete ---


def _retracted(settings: Settings) -> list[tuple[Any, ...]]:
    return _rows(
        settings,
        "SELECT table_name, row_values['security_id'], reason, release, rule, restored_at "
        "FROM retracted_rows ORDER BY retraction_id",
    )


def test_repair_resolution_retracts_what_it_would_have_deleted(store: Settings) -> None:
    repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL)
    # The fact tables hold what a delete would have left.
    assert _bars(store) == [
        (DEAD, date(2021, 5, 27), 10.0, "alpaca_sip"),
        (DEAD, date(2021, 6, 3), 10.0, "fixture"),
        (LIVE, date(2021, 6, 1), 10.0, "alpaca_sip"),
    ]
    assert _rows(store, "SELECT ex_date FROM corporate_actions ORDER BY 1") == [
        (date(2021, 5, 20),)
    ]
    rows = _retracted(store)
    assert [r[0] for r in rows].count("prices_daily") == 3
    assert [r[0] for r in rows].count("corporate_actions") == 1
    for _, sid, reason, release, rule, restored in rows:
        assert (sid, release, restored) == (DEAD, REL, None)
        assert reason.startswith("repair-resolution")
        # The end that judged the key is recorded: GONE's listing, ended by the Form 25.
        assert "GONE NYSE" in rule and "delisted end 2021-06-03 (25-NSE)" in rule


def test_a_dry_run_retracts_nothing_and_says_would_retract(store: Settings) -> None:
    result = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert result.summary().startswith("would retract 3 bar rows")
    assert _retracted(store) == []


def test_a_real_run_summary_says_retracted(store: Settings) -> None:
    result = repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL)
    assert result.summary().startswith("retracted 3 bar rows")


def test_a_key_that_holds_another_sources_revision_is_listed_and_refused(
    store: Settings,
) -> None:
    """`retract` moves every revision of a key; the old delete spared other sources.
    The dry run lists the extra row; the real run refuses before moving anything."""
    with open_for_write(store) as conn:
        insert_row(
            conn,
            "prices_daily",
            _bar(DEAD, date(2021, 6, 2), source="fixture", known=datetime(2021, 6, 4, tzinfo=UTC)),
        )
    before = _bars(store)
    dry = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert len(dry.wider) == 1 and "fixture revision" in dry.wider[0]
    assert "2021-06-02" in dry.wider[0] and any("WIDER" in line for line in dry.lines())
    assert "1 extra rows held by the same keys" in dry.summary()
    with pytest.raises(RepairRefused, match="extra rows would be retracted"):
        repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL)
    assert _bars(store) == before
    assert _retracted(store) == []


def test_a_bar_key_that_holds_another_sources_revision_is_listed_and_refused(
    store: Settings,
) -> None:
    """`retract` moves every revision of a key; the old delete spared other sources.
    The dry run lists the extra row; the real run refuses before moving anything."""
    with open_for_write(store) as conn:
        insert_row(
            conn,
            "prices_daily",
            _bar(DEAD, date(2021, 6, 2), source="fixture", known=datetime(2021, 6, 4, tzinfo=UTC)),
        )
    before = _bars(store)
    dry = _delete_bars(store, dry_run=True)
    assert len(dry.wider) == 1 and "fixture revision" in dry.wider[0]
    assert "2021-06-02" in dry.wider[0] and dry.lines() == [f"  WIDER {dry.wider[0]}"]
    assert "1 extra rows held by the same keys" in dry.summary()
    app = cli.make_app(settings=lambda: store, clock=lambda: RUN)
    shown = CliRunner().invoke(
        app,
        [
            "repair-bars",
            "--security",
            DEAD,
            "--from",
            "2021-06-01",
            "--to",
            "2021-06-15",
            "--release",
            REL,
            "--dry-run",
        ],
    )
    assert shown.exit_code == 0, shown.output
    assert f"  WIDER {dry.wider[0]}" in shown.output
    with pytest.raises(RepairRefused, match="extra rows would be retracted"):
        _delete_bars(store, expect=(3, 1), release=REL)
    assert _bars(store) == before
    assert _retracted(store) == []


def test_a_dividend_dry_run_lists_the_extra_rows_held_by_its_keys(
    dividends: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dry run lists each extra row a retraction would also move, as
    `repair-resolution` does; a real run refuses on any. No stored dividend
    identity reaches the detector today (a second row of the identity makes
    the entry stale first), so the detector's line is stubbed."""
    line = (
        "corporate_actions key ('0000000001', 'b', 'dividend', 2021-06-15) also holds a "
        "fixture revision known 2026-10-04 18:00:00+00:00 (ex-date 2021-06-15)"
    )
    monkeypatch.setattr(repair, "_wider_identities", lambda *a, **k: [line])
    dry = _retract(dividends, dry_run=True)
    assert dry.wider == (line,)
    assert dry.lines() == [f"  WIDER {line}"]
    assert "1 extra rows held by the same keys" in dry.summary()
    monkeypatch.setattr(repair, "reviewed_groups", lambda: LIST)
    app = cli.make_app(settings=lambda: dividends, clock=lambda: RUN)
    shown = CliRunner().invoke(
        app, ["repair-dividends", "--release", REL, "--to", str(EX), "--dry-run"]
    )
    assert shown.exit_code == 0, shown.output
    assert f"  WIDER {line}" in shown.output
    with pytest.raises(RepairRefused, match="extra rows would be retracted"):
        _retract(dividends, expect=1, release=REL)
    assert _actions(dividends) == ALL_ACTIONS
    assert _retracted(dividends) == []


def test_a_redated_spinoff_identity_retracts_in_one_call(store: Settings) -> None:
    child, ex = "0000000003", date(2021, 6, 15)
    with open_for_write(store) as conn:
        insert_row(conn, "listings", _listing(child, "CHILD", date(2021, 6, 1)))
        for day in (ex, ex + timedelta(days=1)):
            insert_row(
                conn,
                "corporate_actions",
                {
                    **_dividend(child, day),
                    "action_type": "spinoff",
                    "ratio_or_amount": 0.25,
                    "source_action_id": DEAD,
                    "known_at": session_close(day),
                },
            )
    dry = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    repair_resolution(store, clock=lambda: RUN, expect=(dry.bar_rows, dry.action_rows), release=REL)
    spin = [r for r in _retracted(store) if "parent" in r[4]]
    assert len(spin) == 2


def _load_apa(settings: Settings) -> None:
    """T388's fixture (`tests/fixtures/form25_withdrawals`) into the store."""
    folder = Path(__file__).parent / "fixtures" / "form25_withdrawals"

    def rows(name: str) -> list[dict[str, str]]:
        with (folder / name).open(newline="") as handle:
            return list(csv.DictReader(handle))

    def utc(text: str) -> datetime:
        return datetime.fromisoformat(text.replace("+0000", "+00:00"))

    with open_for_write(settings) as conn:
        init_schema(conn)
        for r in rows("listings.csv"):
            insert_row(
                conn,
                "listings",
                {
                    **{k: r[k] for k in ("security_id", "ticker", "exchange")},
                    **{k: r[k] for k in ("source", "provenance")},
                    "class_title": r["class_title"] or None,
                    "valid_from": date.fromisoformat(r["valid_from"]),
                    "known_at": utc(r["known_at"]),
                    "ingested_at": utc(r["ingested_at"]),
                    "retracted": r["retracted"] == "True",
                },
            )
        for r in rows("delistings.csv"):
            insert_row(
                conn,
                "delistings",
                {
                    **{k: r[k] for k in ("security_id", "form", "class_title", "exchange")},
                    **{k: r[k] for k in ("source", "provenance")},
                    "filed_at": utc(r["filed_at"]),
                    "effective_on": date.fromisoformat(r["effective_on"]),
                    "known_at": utc(r["known_at"]),
                    "ingested_at": utc(r["ingested_at"]),
                },
            )
        for r in rows("bars.csv"):
            insert_row(
                conn,
                "prices_daily",
                _bar(r["security_id"], date.fromisoformat(r["session"]), close=float(r["close"])),
            )
    _open_release(settings)


APA_ID = "0000006769"


def test_the_apa_fixture_retracts_no_apa_bar_once_the_rule_is_right(settings: Settings) -> None:
    """T388's fixture (the sitting copy's Apache rows): its NYSE and NYSE Chicago
    Form 25s are line withdrawals, so a real run retracts none of APA's bars."""
    _load_apa(settings)
    dry = repair_resolution(settings, clock=lambda: RUN, dry_run=True)
    assert APA_ID not in dry.found.securities
    repair_resolution(
        settings,
        clock=lambda: RUN,
        expect=(dry.bar_rows, dry.action_rows),
        release=REL,
        allow_orphans=dry.orphan_keys,
    )
    assert APA_ID not in {r[1] for r in _retracted(settings)}


def test_the_pre_t388_verdict_retracts_apas_bars_with_the_end_recorded(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.store import delistings

    _load_apa(settings)
    monkeypatch.setattr(delistings, "_withdrawn", lambda *a, **k: None)  # the old reading
    dry = repair_resolution(settings, clock=lambda: RUN, dry_run=True)
    assert APA_ID in dry.found.securities
    repair_resolution(
        settings,
        clock=lambda: RUN,
        expect=(dry.bar_rows, dry.action_rows),
        release=REL,
        allow_orphans=dry.orphan_keys,
    )
    rules = {r[4] for r in _retracted(settings) if r[1] == APA_ID and r[0] == "prices_daily"}
    assert rules
    for rule in rules:
        assert "delisted end" in rule and "(25" in rule and "Chicago" in rule.title()


def test_delete_bars_retracts_with_the_range_as_its_rule(store: Settings) -> None:
    _delete_bars(store, expect=(3, 1), release=REL)
    rows = _retracted(store)
    assert len(rows) == 4
    for _table, sid, reason, release, rule, _ in rows:
        assert (sid, release) == (DEAD, REL)
        assert reason.startswith("repair-bars")
        assert "--from 2021-06-01 --to 2021-06-15" in rule
    assert {r[0] for r in rows} == {"prices_daily", "corporate_actions"}


def test_dividend_repair_retracts_with_the_review_entry_as_its_rule(dividends: Settings) -> None:
    _retract(dividends, expect=1, release=REL)
    [(table, sid, reason, release, rule, restored)] = _retracted(dividends)
    assert (table, sid, release, restored) == ("corporate_actions", DUP, REL, None)
    assert reason.startswith("repair-dividends")
    assert "b" in rule and str(EX) in rule


def test_the_four_repairs_issue_no_delete_on_the_fact_tables() -> None:
    import inspect
    import re

    pattern = re.compile(r"DELETE\s+FROM\s+(prices_daily|corporate_actions|listings|delistings)")
    pattern_fstring = re.compile(r"DELETE\s+FROM\s+\{table\}")
    for fn in (
        repair._delete,
        repair._delete_spinoffs,
        repair.delete_bars,
        repair.retract_dividends,
        repair._delete_identities,
        repair.retract_spinoff_splits,
        repair._delete_split_identities,
        repair.repair_resolution,
    ):
        source = inspect.getsource(fn)
        assert not pattern.search(source), fn.__name__
        assert not pattern_fstring.search(source), fn.__name__


def test_a_repair_without_an_open_release_still_refuses_and_retracts_nothing(
    store: Settings,
) -> None:
    _close_release(store)
    with pytest.raises(RepairRefused, match="no release is open"):
        repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL)
    with pytest.raises(RepairRefused, match="no release is open"):
        _delete_bars(store, expect=(3, 1), release=REL)
    assert _retracted(store) == []


# --- #3330: a repair that changes past reads refuses inside an open paper window ---

WINDOW_START = datetime(2021, 5, 28, 14, tzinfo=UTC)  # first session 2021-05-28


def test_resolution_repair_refuses_inside_an_open_paper_window(store: Settings) -> None:
    open_paper_window(store, WINDOW_START)
    before = _bars(store)
    with pytest.raises(RepairRefused, match="open paper window"):
        repair_resolution(store, clock=lambda: RUN, expect=(3, 1), release=REL)
    assert _bars(store) == before
    assert _rows(store, "SELECT count(*) FROM ingestion_runs") == [(0,)]
    assert repair_resolution(store, clock=lambda: RUN, dry_run=True).bar_rows == 3


def test_delete_bars_refuses_inside_an_open_paper_window(store: Settings) -> None:
    open_paper_window(store, WINDOW_START)
    before = _bars(store)
    with pytest.raises(RepairRefused, match="open paper window"):
        _delete_bars(store, expect=(3, 1), release=REL)
    assert _bars(store) == before
    assert _rows(store, "SELECT count(*) FROM corporate_actions") == [(2,)]
    assert _rows(store, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_delete_bars_dated_before_the_window_is_refused_too(store: Settings) -> None:
    # The window's runs read these bars: a past read must not move under it.
    open_paper_window(store, datetime(2021, 6, 16, 14, tzinfo=UTC))
    with pytest.raises(RepairRefused, match="open paper window"):
        _delete_bars(store, expect=(3, 1), release=REL)
    assert _rows(store, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_dividend_repair_refuses_inside_an_open_paper_window(dividends: Settings) -> None:
    open_paper_window(dividends, datetime(2021, 6, 14, 14, tzinfo=UTC))
    with pytest.raises(RepairRefused, match="open paper window"):
        _retract(dividends, expect=1, release=REL)
    assert _actions(dividends) == ALL_ACTIONS
    assert _rows(dividends, "SELECT count(*) FROM ingestion_runs") == [(0,)]


def test_the_helper_passes_with_no_window_or_nothing_affected(
    store: Settings,
) -> None:
    with duckdb.connect(store.store.path, read_only=True) as conn:
        repair.refuse_inside_open_window(conn, [date(2030, 1, 2)])  # no window open
    open_paper_window(store, WINDOW_START)
    with duckdb.connect(store.store.path, read_only=True) as conn:
        repair.refuse_inside_open_window(conn, [])
        for day in (date(2021, 5, 27), date(2021, 5, 28)):  # before it, on it
            with pytest.raises(RepairRefused, match="first session 2021-05-28"):
                repair.refuse_inside_open_window(conn, [day])


# --- repair-dividends: a combined row beside its legs (#4099) -------------

COMB = "0000000014"


def _add_combined(settings: Settings, amounts: dict[str, float], sid: str = COMB) -> None:
    with open_for_write(settings) as conn:
        for action_id, amount in amounts.items():
            insert_row(conn, "corporate_actions", _cash(sid, action_id, amount=amount))
        insert_row(conn, "prices_daily", _bar(sid, date(2021, 6, 11), close=10.0))


def _live_total(settings: Settings, sid: str) -> float:
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        conn.execute("SET TimeZone='UTC'")
        live = live_actions_as_of(conn, RUN, [sid])
    return float(live.filter(pl.col("action_type") == "dividend")["ratio_or_amount"].sum())


def test_combined_dividend_is_retracted_and_the_legs_kept(dividends: Settings) -> None:
    _add_combined(dividends, {"leg1": 0.18, "leg2": 3.0, "sum": 3.18})
    assert _live_total(dividends, COMB) == pytest.approx(6.36)  # counted twice
    dry = _retract(dividends, dry_run=True)
    assert (dry.combined, dry.identities, dry.action_rows) == (1, 2, 2)
    assert "1 combined" in dry.summary()
    assert any("sum" in line and "leg1" in line for line in dry.combined_lines)
    assert _live_total(dividends, COMB) == pytest.approx(6.36)  # a dry run changes nothing
    _retract(dividends, expect=2, release=REL)
    assert _live_total(dividends, COMB) == pytest.approx(3.18)  # the legs only
    kept = [a for a in _actions(dividends) if a[0] == COMB]
    assert [a[2] for a in kept] == ["leg1", "leg2"]
    # point-in-time (ADR 0029): the retracted row is kept with the rule that judged it
    [(rule,)] = _rows(
        dividends,
        "SELECT rule FROM retracted_rows WHERE row_key[2] = 'sum' AND restored_at IS NULL",
    )
    assert "combined" in rule and "leg1" in rule and "leg2" in rule
    again = _retract(dividends, expect=1, release=REL, dry_run=True)
    assert again.combined == 0


def test_a_combined_pair_with_an_equal_leg_pair_keeps_one_total(dividends: Settings) -> None:
    """GIC's shape: 1.00 + 0.28 = 1.28, stored twice."""
    _add_combined(dividends, {"a": 1.0, "b": 0.28, "c": 1.28, "d": 1.28})
    _retract(dividends, expect=3, release=REL)
    assert _live_total(dividends, COMB) == pytest.approx(1.28)


def test_a_dividend_that_is_no_sum_is_left_alone(dividends: Settings) -> None:
    _add_combined(dividends, {"a": 0.18, "b": 3.0, "c": 3.5})
    result = _retract(dividends, dry_run=True)
    assert result.combined == 0
    assert result.action_rows == 1


def test_the_combined_sum_matches_within_the_config_tolerance(dividends: Settings) -> None:
    _add_combined(dividends, {"x": 0.1, "y": 0.2, "z": 0.3000004})

    def combined(tolerance: float) -> int:
        cfg = dividends.model_copy(
            update={
                "alpaca": dividends.alpaca.model_copy(
                    update={"combined_dividend_tolerance": tolerance}
                )
            }
        )
        return repair.retract_dividends(
            cfg, clock=lambda: RUN, reviewed=LIST, to=EX, dry_run=True
        ).combined

    assert combined(1e-6) == 1
    assert combined(1e-9) == 0


def test_a_combined_row_with_two_revisions_is_stale(dividends: Settings) -> None:
    _add_combined(dividends, {"a": 0.18, "b": 3.0, "c": 3.18})
    with open_for_write(dividends) as conn:
        insert_row(
            conn,
            "corporate_actions",
            _cash(COMB, "c", amount=3.18, known=KNOWN - timedelta(days=1)),
        )
    result = _retract(dividends, dry_run=True)
    assert result.combined == 0
    assert any("revisions" in line for line in result.stale)
    with pytest.raises(RepairRefused, match="stale"):
        _retract(dividends, expect=1, release=REL)


def test_a_combined_row_held_under_a_predecessor_id_is_listed_not_retracted(
    dividends: Settings,
) -> None:
    """The live view re-keys a chained security's actions to its successor, so
    the stored identity is not found under that id: skipped and named."""
    _add_combined(dividends, {"a": 0.18, "b": 3.0, "c": 3.18})
    with duckdb.connect(dividends.store.path, read_only=True) as conn:
        conn.execute("SET TimeZone='UTC'")
        live = live_actions_as_of(conn, RUN, [COMB]).with_columns(
            pl.lit("0000000099").alias("security_id")
        )
        kept, skipped, stale = repair._combined_dividends(
            conn, live, dividends, to=None, retracting=set()
        )
    assert (kept, stale) == ([], [])
    assert len(skipped) == 1 and "predecessor id" in skipped[0]
