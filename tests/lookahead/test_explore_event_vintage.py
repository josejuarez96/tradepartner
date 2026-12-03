"""The explore feature window uses each event's own action vintage."""

from datetime import date, timedelta

import polars as pl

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
