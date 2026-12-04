"""Shadow management policies and their point-in-time inputs."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from tradepartner.picks import shadow, shadow_cmd
from tradepartner.picks.rules import Pick, PickList
from tradepartner.picks.score import Market


def _list(day: date) -> PickList:
    return PickList(
        list_date=day,
        picks=(
            Pick("AAA", 0.5, "sell: close below 9 | hold_days: 2"),
            Pick("BBB", 0.5, "sell: close below 8 | hold_days: 2"),
        ),
        model="test",
        prompt_version="test",
        known_at=datetime(2026, 12, 1, 21, tzinfo=UTC),
    )


def test_policies_share_entry_and_exit_after_known_close() -> None:
    days = [date(2026, 12, d) for d in (2, 3, 4, 7)]
    market = Market(
        opens={"AAA": dict.fromkeys(days, 10.0), "BBB": dict.fromkeys(days, 10.0)},
        closes={
            "AAA": dict(zip(days, (10.0, 8.0, 10.0, 10.0), strict=True)),
            "BBB": dict.fromkeys(days, 10.0),
        },
        dividends={},
        splits={},
        delisted={},
    )
    plans = shadow.build_plans([_list(date(2026, 12, 1))], {}, market, days, None)
    assert {name: plan[0].session for name, plan in plans.items()} == dict.fromkeys(
        shadow.VARIANTS, days[0]
    )
    stated = {r.session: r.weights for r in plans["stated_exit"]}
    assert days[1] not in stated  # the Dec 3 close cannot affect the Dec 3 open
    assert stated[days[2]] == {"BBB": 0.5}
    fixed = {r.session: r.weights for r in plans["fixed_hold"]}
    assert fixed[days[2]] == {}  # two completed sessions after entry


def test_inverse_vol_uses_only_matching_list_risk() -> None:
    day = date(2026, 12, 2)
    listing = _list(date(2026, 12, 1))
    risk = {listing.list_date: {"AAA": 0.1, "BBB": 0.2}}
    market = Market({}, {}, {}, {}, {})
    plans = shadow.build_plans([listing], risk, market, [day], None)
    weights = plans["inverse_vol"][0].weights
    assert weights["AAA"] == 2 / 3
    assert weights["BBB"] == 1 / 3


def test_stated_condition_cannot_fire_before_entry() -> None:
    entry, following = date(2026, 12, 2), date(2026, 12, 3)
    listing = _list(date(2026, 12, 1))
    market = Market({}, {"AAA": {listing.list_date: 8.0, entry: 10.0}}, {}, {}, {})
    plan = shadow.build_plans([listing], {}, market, [entry, following], None)["stated_exit"]
    assert plan == [shadow.Rebalance(entry, {"AAA": 0.5, "BBB": 0.5})]


def test_paired_report_uses_same_sessions_and_standard_error() -> None:
    days = [date(2026, 12, d) for d in (2, 3, 4)]
    result = shadow.paired_report(
        dict(zip(days, (100.0, 102.0, 101.0), strict=True)),
        dict(zip(days, (100.0, 101.0, 103.0), strict=True)),
    )
    assert result.n == 2
    assert result.mean_daily_difference is not None
    assert result.standard_error is not None
    assert result.standard_error > 0


def test_point_in_time_market_discards_later_sessions() -> None:
    first, second = date(2026, 12, 2), date(2026, 12, 3)
    seen: list[datetime] = []

    def load(day: date, cutoff: datetime) -> Market:
        seen.append(cutoff)
        # A source that returns the next close during the first read must not leak it.
        return Market(
            {"AAA": {day: 10.0, second: 999.0 if day == first else 99.0}},
            {"AAA": {day: 10.0, second: 999.0 if day == first else 99.0}},
            {},
            {},
            {},
        )

    market = shadow_cmd.point_in_time_market(
        [first, second], ["AAA"], datetime(2026, 12, 4, tzinfo=UTC), load
    )
    assert seen[0] < seen[1]
    assert market.closes["AAA"] == {first: 10.0, second: 99.0}


def test_state_file_is_separate_and_rerun_is_idempotent(tmp_path: Path) -> None:
    day = date(2026, 12, 2)
    at = datetime(2026, 12, 4, tzinfo=UTC)
    args = (tmp_path, "equal", "slow", at, {day: 101.0}, {day: 1.0}, {day: {"AAA": 10.0}})
    assert shadow_cmd._write_state(*args) == 1
    assert shadow_cmd._write_state(*args) == 0
    rows = [json.loads(line) for line in (tmp_path / "shadow_equal.jsonl").read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["cash"] == 1.0
    assert rows[0]["positions"] == {"AAA": 10.0}


def test_late_risk_row_cannot_change_entry_weights() -> None:
    day = date(2026, 12, 1)
    rows: list[dict[str, object]] = [
        {
            "row": "risk_at_list",
            "book": "slow",
            "list_date": day.isoformat(),
            "known_at": datetime(2026, 12, 2, 16, tzinfo=UTC).isoformat(),
            "names": [{"symbol": "AAA", "vol": 0.1}],
        }
    ]
    assert shadow_cmd._risk(rows, "slow", datetime(2026, 12, 4, tzinfo=UTC)) == {}


def test_shadow_failure_does_not_fail_nightly(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object, **kwargs: object) -> str:
        raise ValueError("missing bars")

    monkeypatch.setattr(shadow_cmd, "run_book", broken)
    result = shadow_cmd.nightly_step(
        object(),
        lambda: datetime(2026, 12, 4, tzinfo=UTC),
        "slow",  # type: ignore[arg-type]
    )
    assert "shadow skipped (ValueError: missing bars)" in result
