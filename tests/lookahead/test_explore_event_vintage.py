"""The explore feature window uses each event's own action vintage."""

from datetime import date, datetime, timedelta

import polars as pl
import pytest

from tradepartner.calendar import all_sessions, session_close
from tradepartner.explore.engine import _price_windows


def test_a_later_split_revision_does_not_change_an_earlier_event() -> None:
    days = [d for d in all_sessions() if d >= date(2021, 1, 4)][:4]
    panel = pl.DataFrame(
        {
            "security_id": ["A"] * 4,
            "session": days,
            "cl": [session_close(day) for day in days],
        }
    )
    raw = panel.select("security_id", "session").with_columns(pl.lit(100.0).alias("close"))
    actions = pl.DataFrame(
        {
            "security_id": ["A", "A"],
            "action_type": ["split", "split"],
            "source_action_id": ["split-1", "split-1"],
            "ex_date": [days[1], days[1]],
            "known_at": [session_close(days[0]), session_close(days[2]) + timedelta(hours=1)],
            "cancelled": [False, False],
            "factor": [0.5, 0.25],
        }
    )
    window = _price_windows(panel.with_row_index("rid"), raw.reverse(), actions).for_security(
        "A", 3
    )
    assert window[1, 1:].tolist() == [50.0, 100.0, 100.0]
    assert window[2, 2:].tolist() == [50.0, 100.0]
    assert window[3, 3] == 25.0


def test_a_retyped_revision_retires_the_old_split() -> None:
    days = [d for d in all_sessions() if d >= date(2021, 1, 4)][:4]
    panel = pl.DataFrame(
        {"security_id": ["A"] * 4, "session": days, "cl": [session_close(d) for d in days]}
    ).with_row_index("rid")
    raw = panel.select("security_id", "session").with_columns(pl.lit(100.0).alias("close"))
    actions = pl.DataFrame(
        {
            "security_id": ["A", "A"],
            "action_type": ["split", "other"],
            "source_action_id": ["same-id", "same-id"],
            "ex_date": [days[1], days[1]],
            "known_at": [session_close(days[0]), session_close(days[2]) + timedelta(hours=1)],
            "cancelled": [False, False],
            "factor": [0.5, None],
        }
    )
    window = _price_windows(panel, raw, actions).for_security("A", 3)
    assert window[2, 2] == 50.0
    assert window[3, 3] == 100.0


def _split_case(split_known: datetime) -> pl.Series:
    """rel_volume(3) of one name trading 1,000 shares a day before a 2-for-1 split
    (ex-date the fifth day) and 2,000 after it: the same trading on one share basis."""
    days = [d for d in all_sessions() if d >= date(2021, 1, 4)][:7]
    panel = pl.DataFrame(
        {"security_id": ["A"] * 7, "session": days, "cl": [session_close(d) for d in days]}
    ).with_row_index("rid")
    raw = panel.select("security_id", "session").with_columns(
        pl.lit(100.0).alias("close"),
        pl.Series("volume", [1000, 1000, 1000, 1000, 2000, 2000, 2000]),
    )
    actions = pl.DataFrame(
        {
            "security_id": ["A"],
            "action_type": ["split"],
            "source_action_id": ["split-1"],
            "ex_date": [days[4]],
            "known_at": [split_known],
            "cancelled": [False],
            "factor": [0.5],
        }
    )
    return _price_windows(panel, raw, actions).rel_volume(3)


def test_rel_volume_reads_volume_on_the_split_basis_of_the_event() -> None:
    """#3869: a split between the base bars and the event leaves the ratio at 1."""
    days = [d for d in all_sessions() if d >= date(2021, 1, 4)][:7]
    got = _split_case(session_close(days[3]))
    assert got.to_list() == [None, None, None, 1.0, 1.0, 1.0, 1.0]


def test_rel_volume_ignores_a_split_known_after_the_event() -> None:
    """A split learned after day five's close leaves that event on raw volume (2,000
    against 1,000s, a ratio of 2); from the close it is known, the basis is adjusted."""
    days = [d for d in all_sessions() if d >= date(2021, 1, 4)][:7]
    got = _split_case(session_close(days[4]) + timedelta(hours=1))
    assert got.to_list() == pytest.approx([None, None, None, 1.0, 2.0, 1.0, 1.0])


def test_a_dividend_never_rescales_volume() -> None:
    """Only a split changes the share count: a dividend factor adjusts closes, not volume."""
    days = [d for d in all_sessions() if d >= date(2021, 1, 4)][:5]
    panel = pl.DataFrame(
        {"security_id": ["A"] * 5, "session": days, "cl": [session_close(d) for d in days]}
    ).with_row_index("rid")
    raw = panel.select("security_id", "session").with_columns(
        pl.lit(100.0).alias("close"), pl.lit(1000).alias("volume")
    )
    actions = pl.DataFrame(
        {
            "security_id": ["A"],
            "action_type": ["dividend"],
            "source_action_id": ["div-1"],
            "ex_date": [days[3]],
            "known_at": [session_close(days[0])],
            "cancelled": [False],
            "factor": [0.5],
        }
    )
    windows = _price_windows(panel, raw, actions)
    assert windows.rel_volume(2).to_list() == [None, None, 1.0, 1.0, 1.0]
    assert windows.for_security("A", 1)[1, 3] == 50.0  # the close does take it
