"""Scale guard for stored statement facts (#4124)."""

from __future__ import annotations

from datetime import UTC, date, datetime

import polars as pl

from tradepartner.store.statement_scale_guard import drop_scale_flagged, scale_flagged

_ENDS = [date(2020, 3, 31), date(2020, 6, 30), date(2020, 9, 30), date(2020, 12, 31)]


def _frame(values: list[float], sid: str = "A", name: str = "net_income") -> pl.DataFrame:
    return pl.DataFrame(
        {
            "security_id": [sid] * len(values),
            "fact_name": [name] * len(values),
            "period_end": _ENDS[: len(values)],
            "period_days": [90] * len(values),
            "known_at": [datetime(2020, m, 15, tzinfo=UTC) for m in (5, 8, 11, 12)][: len(values)],
            "value": values,
        }
    ).with_columns(pl.col("known_at").dt.cast_time_unit("us"))


def test_1000x_outlier_between_normal_quarters_is_flagged_and_recovery_kept() -> None:
    f = _frame([13_000_000.0, 13_500_000.0, 13_454.0, 14_000_000.0])
    assert scale_flagged(f).to_list() == [False, False, True, False]
    assert drop_scale_flagged(f)["value"].to_list() == [13_000_000.0, 13_500_000.0, 14_000_000.0]


def test_large_outlier_is_flagged() -> None:
    f = _frame([13_000.0, 13_500.0, 13_454_000.0, 14_000.0])
    assert scale_flagged(f).to_list() == [False, False, True, False]


def test_first_figure_wrong_does_not_drop_the_correct_one() -> None:
    f = _frame([13_454.0, 13_000_000.0, 13_500_000.0])
    assert scale_flagged(f).to_list() == [False, False, False]


def test_genuine_10x_jump_is_kept() -> None:
    f = _frame([1_000_000.0, 10_000_000.0, 11_000_000.0])
    assert scale_flagged(f).to_list() == [False, False, False]


def test_other_security_and_field_do_not_compare() -> None:
    a = _frame([13_000_000.0], "A")
    b = _frame([13_454.0], "B", "revenue")
    assert scale_flagged(pl.concat([a, b])).to_list() == [False, False]


def test_no_look_ahead_verdict_uses_only_rows_given_and_prior_known() -> None:
    full = _frame([13_000_000.0, 13_500_000.0, 13_454.0, 14_000_000.0])
    cut = full.filter(pl.col("known_at") <= datetime(2020, 11, 20, tzinfo=UTC))
    assert cut.height == 3
    # as of the cut the outlier has no later figure yet, so it is not flagged
    assert scale_flagged(cut).to_list() == [False, False, False]
    assert scale_flagged(full).to_list() == [False, False, True, False]
    # a prior figure known only after the row does not judge it
    late_prior = full.with_columns(
        pl.when(pl.col("period_end") == _ENDS[1])
        .then(datetime(2021, 1, 1, tzinfo=UTC))
        .otherwise(pl.col("known_at"))
        .alias("known_at")
    )
    assert scale_flagged(late_prior).to_list() == [False, False, False, False]


def test_persistent_rescale_is_kept() -> None:
    f = _frame([13_000_000.0, 13_500_000.0, 13_454.0, 13_900.0])
    assert scale_flagged(f).to_list() == [False, False, False, False]
