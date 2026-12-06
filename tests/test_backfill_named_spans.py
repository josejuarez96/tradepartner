"""A named hole fill fetches hole spans, not months of history (#4218).

`--fill-holes --security` judged every month of the `--since` window, so a
name with a few missing sessions cost one fetch per month, and a one-session
gap inside a month with bars was seen only between that month's traded bars.
It now lists the sessions of the trading calendar the resolver at the run
assigns the id and the store has no bar for, and fetches each run of them
once.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import duckdb
import pytest
from test_backfill import LATER, SINCE, _backfill, _drop_bars, _History, _holes, _sessions

from tradepartner.backfill import FILLED, fill_holes
from tradepartner.config import Settings

DAY = date(2019, 5, 15)
OTHER_DAY = date(2019, 5, 22)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 1},
    )


def _counts(settings: Settings) -> dict[str, int]:
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        return dict(
            conn.execute("SELECT security_id, count(*) FROM prices_daily GROUP BY 1").fetchall()  # type: ignore[arg-type]
        )


def test_a_one_session_gap_inside_a_month_with_bars_is_one_span(settings: Settings) -> None:
    from test_ingest import ACME

    assert _backfill(settings, _History()).ok
    _drop_bars(settings, ACME, (DAY, DAY))
    before = _counts(settings)
    found = fill_holes(
        settings,
        prices=_History(),
        since=SINCE,
        clock=lambda: LATER,
        dry_run=True,
        securities=[ACME],
    )
    assert _holes(found) == [(ACME, (DAY, DAY))]
    assert found.spans == 1
    prices = _History()
    result = fill_holes(
        settings, prices=prices, since=SINCE, clock=lambda: LATER, securities=[ACME]
    )
    assert [r.status for r in result.runs] == [FILLED], result.runs
    assert result.spans == 1 and result.spans_line() == "1 hole spans fetched"
    # One request per kind, for that one session: no month of history is asked for.
    assert {(kind, start, end) for kind, start, end in prices.calls} == {
        ("bars", DAY, DAY),
        ("actions", DAY, DAY),
    }
    after = _counts(settings)
    assert after[ACME] == before[ACME] + 1
    assert {k: v for k, v in after.items() if k != ACME} == {
        k: v for k, v in before.items() if k != ACME
    }


def test_two_gaps_are_two_spans_and_neighbours_one(settings: Settings) -> None:
    from test_ingest import ACME

    assert _backfill(settings, _History()).ok
    run = _sessions(date(2019, 5, 6), date(2019, 5, 8))  # three consecutive sessions
    _drop_bars(settings, ACME, (run[0], run[-1]))
    _drop_bars(settings, ACME, (OTHER_DAY, OTHER_DAY))
    prices = _History()
    result = fill_holes(
        settings, prices=prices, since=SINCE, clock=lambda: LATER, securities=[ACME]
    )
    assert [r.status for r in result.runs] == [FILLED, FILLED]
    assert result.spans == 2
    assert [c[1:] for c in prices.calls if c[0] == "bars"] == [
        (run[0], run[-1]),
        (OTHER_DAY, OTHER_DAY),
    ]


def test_a_span_never_crosses_a_session_the_store_holds(settings: Settings) -> None:
    from test_ingest import ACME

    assert _backfill(settings, _History()).ok
    friday, monday = date(2019, 5, 10), date(2019, 5, 13)  # a weekend between: one span
    _drop_bars(settings, ACME, (friday, monday))
    found = fill_holes(
        settings,
        prices=_History(),
        since=SINCE,
        clock=lambda: LATER,
        dry_run=True,
        securities=[ACME],
    )
    assert _holes(found) == [(ACME, (friday, monday))]
    assert found.spans == 1


def test_a_named_fill_with_no_gap_fetches_nothing(settings: Settings) -> None:
    from test_ingest import ACME

    assert _backfill(settings, _History()).ok
    prices = _History()
    result = fill_holes(
        settings, prices=prices, since=SINCE, clock=lambda: LATER, securities=[ACME]
    )
    assert result.runs == () and result.spans == 0 and prices.calls == []


def test_the_unnamed_fill_still_judges_months(settings: Settings) -> None:
    from test_ingest import ACME

    assert _backfill(settings, _History()).ok
    _drop_bars(settings, ACME, (DAY, DAY))
    found = fill_holes(settings, prices=_History(), since=SINCE, clock=lambda: LATER, dry_run=True)
    assert found.spans == 0  # a month with bars, one interior gap: the month, as before
    assert all(hole.window[1] - hole.window[0] > timedelta(days=5) for hole in found.holes)


def test_holes_are_judged_with_the_listings_known_at_the_run(settings: Settings) -> None:
    """No look-ahead: a listing first known after the run's clock gives it no span."""
    from test_ingest import ACME

    assert _backfill(settings, _History()).ok
    _drop_bars(settings, ACME, (DAY, DAY))
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "UPDATE listings SET known_at = ?, ingested_at = ? WHERE security_id = ?",
            [LATER + timedelta(days=1)] * 2 + [ACME],
        )
    early = fill_holes(
        settings,
        prices=_History(),
        since=SINCE,
        clock=lambda: LATER,
        dry_run=True,
        securities=[ACME],
    )
    assert early.holes == () and early.spans == 0
    late = fill_holes(
        settings,
        prices=_History(),
        since=SINCE,
        clock=lambda: LATER + timedelta(days=2),
        dry_run=True,
        securities=[ACME],
    )
    assert _holes(late) == [(ACME, (DAY, DAY))]


def test_a_bar_known_after_the_run_still_counts_as_missing(settings: Settings) -> None:
    from test_ingest import ACME

    assert _backfill(settings, _History()).ok
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "UPDATE prices_daily SET known_at = ?, ingested_at = ? "
            "WHERE security_id = ? AND session = ?",
            [LATER + timedelta(days=1)] * 2 + [ACME, DAY],
        )
    found = fill_holes(
        settings,
        prices=_History(),
        since=SINCE,
        clock=lambda: LATER,
        dry_run=True,
        securities=[ACME],
    )
    assert _holes(found) == [(ACME, (DAY, DAY))]


def test_a_named_id_with_no_bars_does_not_crash(settings: Settings) -> None:
    from test_ingest import ACME

    assert _backfill(settings, _History()).ok
    _drop_bars(settings, ACME, (SINCE, date(2019, 12, 31)))
    found = fill_holes(
        settings,
        prices=_History(),
        since=SINCE,
        clock=lambda: LATER,
        dry_run=True,
        securities=[ACME],
    )
    assert found.spans >= 1
