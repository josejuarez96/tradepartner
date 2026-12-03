"""The pick book's kill switch and broker reconciliation (spike pick-book-guard)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from test_picks import NOW, _store_with_bars, listing
from typer.testing import CliRunner

from tradepartner import cli
from tradepartner.adapters.broker import Asset, Fill, Order, OrderRequest, OrderStatus, Side
from tradepartner.adapters.fake_broker import FakeBroker, SetPosition
from tradepartner.config import RiskConfig, Settings
from tradepartner.picks import guard, reconcile
from tradepartner.picks.reconcile import Sent

GCFG, RISK = guard.GuardConfig(), RiskConfig()
T0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


def row(kind: str, minutes: int = 0, book: str = "daily", **kw: object) -> dict[str, object]:
    at = (T0 + timedelta(minutes=minutes)).isoformat()
    return {"book": book, "type": kind, "at": at, **kw}


# --- derived switch (pure) -------------------------------------------------


def test_fresh_book_is_open() -> None:
    assert not guard.derive([], GCFG).engaged


def test_stop_engages_and_resume_is_the_only_release() -> None:
    rows = [row("equity", equity=100.0), row("stop", 1, cause="manual", reason="because")]
    state = guard.derive(rows, GCFG)
    assert state.engaged and state.cause == guard.MANUAL and state.detail == "because"
    # an equity reading, a clean run or time does not open it
    rows += [
        row("equity", 2, equity=120.0),
        row("run_start", 3, run_id="r"),
        row("run_end", 4, outcome="ok"),
    ]
    assert guard.derive(rows, GCFG).engaged
    rows.append(row("resume", 5, reason="checked", equity=120.0))
    assert not guard.derive(rows, GCFG).engaged


def test_a_run_that_never_ended_engages_until_resume() -> None:
    rows = [row("run_start", run_id="r1")]
    state = guard.derive(rows, GCFG)
    assert state.engaged and state.cause == guard.CRASHED
    assert not guard.derive([*rows, row("run_end", 1, outcome="ok")], GCFG).engaged
    assert not guard.derive([*rows, row("resume", 1, reason="x", equity=90.0)], GCFG).engaged


def test_another_books_rows_never_count(tmp_path: Path) -> None:
    guard.append(tmp_path, "other", "stop", T0, reason="x")
    guard.append(tmp_path, "other", "run_start", T0, run_id="r")
    assert not guard.derive(guard.rows(tmp_path, "daily"), GCFG).engaged
    assert guard.derive(guard.rows(tmp_path, "other"), GCFG).engaged


def test_append_needs_tz_aware_time(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        guard.append(tmp_path, "daily", "stop", datetime(2026, 12, 1), reason="x")  # noqa: DTZ001


# --- triggers (pure) -------------------------------------------------------


def _state(*rows: dict[str, object], cfg: guard.GuardConfig = GCFG) -> guard.SwitchState:
    return guard.derive(rows, cfg)


def test_drawdown_from_high_water_is_strict() -> None:
    state = _state(row("equity", equity=100.0), row("equity", 1, equity=200.0))
    cfg = guard.GuardConfig(max_drawdown=0.25, hard_loss_line=0.9)
    assert guard.triggers(state, 150.0, cfg, RISK) is None  # exactly 25 %
    assert guard.triggers(state, 149.99, cfg, RISK) == guard.DRAWDOWN


def test_drawdown_limit_defaults_to_risk_config() -> None:
    state = _state(row("equity", equity=1000.0), cfg=GCFG)
    cfg = guard.GuardConfig(hard_loss_line=1.0)
    assert guard.triggers(state, 1000 * (1 - RISK.max_drawdown) + 1, cfg, RISK) is None
    assert guard.triggers(state, 1000 * (1 - RISK.max_drawdown) - 1, cfg, RISK) == guard.DRAWDOWN


def test_hard_loss_from_start_capital_wins_over_drawdown() -> None:
    cfg = guard.GuardConfig(start_capital=100.0, hard_loss_line=0.20, max_drawdown=0.05)
    state = _state(row("equity", equity=100.0), cfg=cfg)
    assert guard.triggers(state, 80.0, cfg, RISK) == guard.DRAWDOWN  # 20 % exactly: not beyond
    assert guard.triggers(state, 79.9, cfg, RISK) == guard.HARD_LOSS


def test_first_equity_is_the_reference_without_start_capital() -> None:
    state = _state(row("equity", equity=500.0))
    assert state.reference == 500.0
    assert guard.triggers(state, 399.0, GCFG, RISK) == guard.HARD_LOSS


def test_resume_resets_reference_and_peak() -> None:
    state = _state(
        row("equity", equity=100.0),
        row("engage", 1, cause="hard_loss", reason="r"),
        row("resume", 2, reason="ok", equity=70.0),
    )
    assert (state.reference, state.high_water) == (70.0, 70.0)
    assert guard.triggers(state, 69.0, GCFG, RISK) is None


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
def test_bad_equity_raises(bad: float) -> None:
    with pytest.raises(ValueError):
        guard.triggers(_state(), bad, GCFG, RISK)


def test_liquidation_sells_longs_and_covers_shorts() -> None:
    orders = guard.liquidation_orders(
        {"AAA": 10.5, "BBB": -3.0, "CCC": 0.0}, date(2026, 12, 7), "daily", 0
    )
    got = {(o.symbol, o.side): o.quantity for o in orders}
    assert got == {("AAA", Side.SELL): 10.0, ("BBB", Side.BUY): 3.0}
    again = guard.liquidation_orders({"AAA": 10.5, "BBB": -3.0}, date(2026, 12, 7), "daily", 0)
    assert [o.client_order_id for o in again] == [o.client_order_id for o in orders]


# --- reconciliation breaks (pure) -----------------------------------------


def _order(cid: str, sym: str, side: Side, filled: float | None, status: OrderStatus) -> Order:
    return Order(
        cid,
        sym,
        side,
        None if filled else 100.0,
        filled,
        status,
        NOW,
        "b-" + cid,
        filled,
        50.0 if filled else None,
        NOW if filled else None,
    )


def _fill(cid: str, sym: str, side: Side, qty: float) -> Fill:
    return Fill(cid, sym, side, qty, 50.0, NOW, "f-" + cid)


SENT = [Sent("o1", "AAA", Side.BUY, NOW)]
FILLED = {"o1": _order("o1", "AAA", Side.BUY, 10.0, OrderStatus.FILLED)}


def kinds(**kw: object) -> list[str]:
    args: dict[str, object] = {
        "sent": SENT,
        "orders": FILLED,
        "open_orders": [],
        "fills": [_fill("o1", "AAA", Side.BUY, 10.0)],
        "positions": {"AAA": 10.0},
        "tolerance": 1e-6,
    }
    args.update(kw)
    return [b.kind for b in reconcile.check(**args)]  # type: ignore[arg-type]


def test_clean_book_has_no_breaks() -> None:
    assert kinds() == []


def test_unknown_position() -> None:
    assert kinds(positions={"AAA": 10.0, "ZZZ": 4.0}) == [reconcile.UNKNOWN_POSITION]


def test_quantity_mismatch_and_lost_position() -> None:
    assert kinds(positions={"AAA": 9.0}) == [reconcile.QUANTITY_MISMATCH]
    assert kinds(positions={}) == [reconcile.QUANTITY_MISMATCH]


def test_missing_fill() -> None:
    assert kinds(fills=[]) == [reconcile.MISSING_FILL]


def test_missing_order_at_broker() -> None:
    assert reconcile.MISSING_ORDER in kinds(orders={"o1": None}, fills=[], positions={})


def test_order_the_book_never_sent() -> None:
    stray = _order("zz", "AAA", Side.BUY, None, OrderStatus.ACCEPTED)
    assert kinds(open_orders=[stray]) == [reconcile.UNKNOWN_ORDER]
    assert kinds(fills=[_fill("o1", "AAA", Side.BUY, 10.0), _fill("zz", "BBB", Side.BUY, 1.0)]) == [
        reconcile.UNKNOWN_ORDER
    ]


def test_tolerance_is_config() -> None:
    assert kinds(positions={"AAA": 10.0000005}) == []
    assert kinds(positions={"AAA": 10.1}, tolerance=0.5) == []


# --- commands, with FakeBroker --------------------------------------------


class Desk:
    """An app wired to one FakeBroker and a tmp store; `book` names the pick book."""

    def __init__(self, settings: Settings, tmp_path: Path, broker: FakeBroker) -> None:
        self.broker, self.dir = broker, tmp_path / "data" / "picks"
        self.now = NOW
        self.app = cli.make_app(
            settings=lambda: settings, clock=lambda: self.now, broker=lambda s, c, b: broker
        )
        self.file = tmp_path / "list.txt"
        self.file.write_text(listing("AAA,0.05,x"))

    def run(self, *args: str, send: bool = True) -> tuple[int, str]:
        cmd = ["picks", "run", "--file", str(self.file), *(["--no-dry-run"] if send else [])]
        r = CliRunner().invoke(self.app, [*cmd, *args])
        return r.exit_code, r.output

    def do(self, *args: str) -> tuple[int, str]:
        r = CliRunner().invoke(self.app, ["picks", *args])
        return r.exit_code, r.output

    def rows(self, book: str = "daily") -> list[dict[str, object]]:
        return guard.rows(self.dir, book)


def make_desk(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **env: str
) -> Desk:
    monkeypatch.delenv("PICKS_BOOK_ID", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    _store_with_bars(settings, ["AAA"])
    broker = FakeBroker(
        clock=lambda: NOW,
        price_of=lambda s: 50.0,
        auto_fill=False,
        assets=FakeBroker.active_assets("AAA", "BBB"),
        paper=True,
    )
    return Desk(settings, tmp_path, broker)


def test_a_clean_run_records_equity_run_and_reconcile(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    code, out = d.run()
    assert code == 0 and "sent buy AAA" in out, out
    kinds_ = [r["type"] for r in d.rows()]
    assert kinds_ == ["equity", "run_start", "run_end"]
    assert reconcile.last_result(d.dir, "daily")["ok"] is True  # type: ignore[index]
    assert [s.symbol for s in reconcile.sent_orders(d.dir, "daily")] == ["AAA"]
    assert d.run()[0] == 0  # the same list again is "already sent", still allowed


def test_manual_stop_blocks_run_and_says_why_then_resume_releases(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    assert d.do("stop", "--reason", "owner is away")[0] == 0
    code, out = d.run()
    assert code == 1 and "ENGAGED (manual)" in out and "owner is away" in out
    assert d.broker.open_orders() == []
    assert d.run(send=False)[0] == 1  # a dry run is refused the same way
    assert d.do("resume", "--reason", "back")[0] == 0
    resumed = [r for r in d.rows() if r["type"] == "resume"]
    assert len(resumed) == 1 and resumed[0]["reason"] == "back" and resumed[0]["equity"] == 100000.0
    assert d.run()[0] == 0 and len(d.broker.open_orders()) == 1


def test_stop_and_resume_need_a_reason_and_resume_needs_an_engaged_switch(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    assert d.do("stop", "--reason", " ")[0] == 1
    code, out = d.do("resume", "--reason", "x")
    assert code == 1 and "not stopped" in out


def test_drawdown_engages_and_blocks(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="100000")
    guard.append(d.dir, "daily", "equity", NOW - timedelta(days=1), equity=200_000.0)
    code, out = d.run()  # equity 100k is 50 % under the 200k peak, 0 % under the start
    assert code == 1 and "engaged (drawdown)" in out
    assert d.broker.open_orders() == []
    assert guard.derive(d.rows(), guard.GuardConfig()).cause == guard.DRAWDOWN
    assert "ENGAGED (drawdown)" in d.run()[1]


def hold(d: Desk, sym: str, qty: float) -> None:
    """The book itself traded `qty` of `sym` (negative: a short), filled at the broker."""
    from tradepartner.adapters.broker import PositionIntent
    from tradepartner.picks import record

    side = Side.BUY if qty > 0 else Side.SELL
    intent = PositionIntent.BUY_TO_OPEN if qty > 0 else PositionIntent.SELL_TO_OPEN
    req = OrderRequest(f"seed-{sym}", sym, side, quantity=abs(qty), position_intent=intent)
    d.broker.submit(req)
    d.broker.simulate_fill(req.client_order_id)
    reconcile.note_sent(d.dir, "daily", req, NOW)
    record.note_opened(d.dir, "daily", sym, NOW)


def test_hard_loss_plans_only_a_full_liquidation(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    d.broker.set_asset("BBB", Asset(True, True, "active", None, True, True, True))
    hold(d, "BBB", -4.0)
    dry_code, dry_out = d.run(send=False)
    assert dry_code == 0 and "would liquidate sell AAA 10.0" in dry_out
    assert "hard loss line crossed" in dry_out
    assert d.broker.open_orders() == []
    code, out = d.run()  # the list in the file is ignored: only the exit is sent
    assert code == 0 and "liquidate buy BBB 4.0" in out, out
    sent = {(o.symbol, o.side): o.quantity for o in d.broker.open_orders()}
    assert sent == {("AAA", Side.SELL): 10.0, ("BBB", Side.BUY): 4.0}
    assert guard.derive(d.rows(), guard.GuardConfig()).cause == guard.HARD_LOSS
    again = d.run()
    assert again[0] == 0 and len(d.broker.open_orders()) == 2  # same ids, nothing new


def test_hard_loss_with_nothing_held_submits_nothing_and_resume_resets(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    assert d.run()[0] == 0 and d.broker.open_orders() == []
    assert d.run()[0] == 0 and "nothing to liquidate" in d.run()[1]
    assert d.do("resume", "--reason", "accept the loss")[0] == 0
    monkeypatch.delenv("PICKS_GUARD_START_CAPITAL")
    code, out = d.run()  # reference is now the 100k at resume
    assert code == 0 and "sent buy AAA" in out, out


def test_a_refused_real_run_engages_but_a_dry_run_does_not(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    d.file.write_text("nonsense")
    assert d.run(send=False)[0] == 1
    assert not guard.derive(d.rows(), guard.GuardConfig()).engaged
    code, out = d.run()
    assert code == 1 and "bad pick file" in out and "run_failed" in out
    assert guard.derive(d.rows(), guard.GuardConfig()).cause == guard.RUN_FAILED
    d.file.write_text(listing("AAA,0.05,x"))
    assert "ENGAGED (run_failed)" in d.run()[1] and d.broker.open_orders() == []


def test_a_crashed_run_blocks_the_next(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    guard.append(d.dir, "daily", "run_start", NOW - timedelta(hours=1), run_id="gone")
    code, out = d.run()
    assert code == 1 and "run_crashed" in out and "never ended" in out
    assert d.do("resume", "--reason", "looked")[0] == 0
    assert d.run()[0] == 0


def test_a_crash_inside_the_run_engages(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    d.broker.script_call_fault("submit", RuntimeError("broker down"))
    result = CliRunner().invoke(d.app, ["picks", "run", "--file", str(d.file), "--no-dry-run"])
    assert result.exit_code != 0
    state = guard.derive(d.rows(), guard.GuardConfig())
    assert state.engaged and state.cause == guard.RUN_FAILED
    assert [r["outcome"] for r in d.rows() if r["type"] == "run_end"] == ["failed"]


@pytest.mark.parametrize(
    ("setup", "word"),
    [
        (lambda b: b.apply_account(SetPosition("ZZZ", 3.0)), "unknown_position"),
        (
            lambda b: b.submit(OrderRequest("stray-1", "AAA", Side.BUY, notional=100.0)),
            "unknown_order",
        ),
    ],
)
def test_run_reconciles_first_and_refuses_on_a_break(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setup: object,
    word: str,
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    setup(d.broker)  # type: ignore[operator]
    code, out = d.run()
    assert code == 1 and f"BREAK {word}" in out and "reconcile_break" in out
    assert [
        o.client_order_id for o in d.broker.open_orders() if o.client_order_id != "stray-1"
    ] == []
    assert guard.derive(d.rows(), guard.GuardConfig()).cause == guard.RECONCILE_BREAK
    assert reconcile.last_result(d.dir, "daily")["ok"] is False  # type: ignore[index]
    assert "ENGAGED (reconcile_break)" in d.run()[1]


def test_reconcile_command_finds_a_mismatch_after_a_run(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    assert d.run()[0] == 0
    code, out = d.do("reconcile")
    assert code == 0 and "no breaks" in out
    (oid,) = [o.client_order_id for o in d.broker.open_orders()]
    d.broker.apply(
        oid, __import__("tradepartner.adapters.fake_broker", fromlist=["FillAt"]).FillAt()
    )
    assert d.do("reconcile")[0] == 0
    d.broker.apply_account(SetPosition("AAA", 1.0))  # the broker's holding drifts
    code, out = d.do("reconcile")
    assert code == 1 and "quantity_mismatch AAA" in out
    assert guard.derive(d.rows(), guard.GuardConfig()).cause == guard.RECONCILE_BREAK
    assert len([r for r in [reconcile.last_result(d.dir, "daily")] if r]) == 1


def test_a_missing_fill_is_reported(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.adapters.fake_broker import FillAt

    d = make_desk(settings, tmp_path, monkeypatch)
    assert d.run()[0] == 0
    (oid,) = [o.client_order_id for o in d.broker.open_orders()]
    d.broker.apply(oid, FillAt())
    d.broker._fill_hidden_reads.clear()
    d.broker._fills.clear()  # the broker lists the order filled but no fill rows
    code, out = d.do("reconcile")
    assert code == 1 and "missing_fill AAA" in out


def test_status_shows_positions_cash_switch_reconcile_and_run(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    code, out = d.do("status")
    assert code == 0 and "kill switch: open" in out and "last reconcile: never" in out
    assert d.run()[0] == 0
    d.do("stop", "--reason", "pause")
    code, out = d.do("status")
    assert code == 0
    for word in ("equity $100,000.00", "cash $", "positions:", "ENGAGED (manual)", "pause"):
        assert word in out, out
    assert "last reconcile:" in out and "ok" in out and "last run: ok" in out


def test_a_second_books_records_never_affect_this_one(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    assert d.do("stop", "--book", "other", "--reason", "x")[0] == 0
    guard.append(d.dir, "other", "run_start", NOW, run_id="r")
    reconcile.note_sent(d.dir, "other", OrderRequest("other-1", "ZZZ", Side.BUY, notional=1.0), NOW)
    code, out = d.run()  # book `daily`
    assert code == 0 and "sent buy AAA" in out, out
    assert d.do("reconcile")[0] == 0  # the other book's logged order is not this book's
    assert d.do("status")[1].count("kill switch: open") == 1
    assert "ENGAGED (manual)" in d.do("status", "--book", "other")[1]
    assert d.do("resume", "--book", "other", "--reason", "done")[0] == 0
    assert not guard.derive(d.rows("daily"), guard.GuardConfig()).engaged


def test_picks_modules_import_no_llm() -> None:
    import ast

    for name in ("guard", "reconcile", "guard_cmd"):
        path = Path(__file__).resolve().parents[1] / "src/tradepartner/picks" / f"{name}.py"
        for node in ast.walk(ast.parse(path.read_text())):
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
            assert not any("research" in m.split(".") or "llm" in m for m in mods), path


def test_hard_loss_never_touches_a_position_the_book_did_not_open(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    d.broker.apply_account(SetPosition("BBB", 7.0))  # the strategy book's
    code, out = d.run()
    assert code == 0 and "not liquidating BBB" in out
    assert [o.symbol for o in d.broker.open_orders()] == ["AAA"]


def test_liquidation_skips_a_name_with_an_open_order_and_retries_after_a_broker_error(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    d.broker.script_call_fault("submit", RuntimeError("down"))
    assert (
        CliRunner().invoke(d.app, ["picks", "run", "--file", str(d.file), "--no-dry-run"]).exit_code
        != 0
    )
    assert guard.derive(d.rows(), guard.GuardConfig()).cause == guard.HARD_LOSS
    d.now = NOW + timedelta(days=1)  # a new UTC day: a new id, but nothing is open yet
    assert d.run()[0] == 0 and len(d.broker.open_orders()) == 1
    d.now = NOW + timedelta(days=2)
    assert "still open" in d.run()[1] and len(d.broker.open_orders()) == 1


def test_resume_retires_orders_the_broker_never_had_and_duplicates_count_once(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    reconcile.note_sent(d.dir, "daily", OrderRequest("lost-1", "AAA", Side.BUY, notional=1.0), NOW)
    reconcile.note_sent(d.dir, "daily", OrderRequest("lost-1", "AAA", Side.BUY, notional=1.0), NOW)
    assert len(reconcile.sent_orders(d.dir, "daily")) == 1
    code, out = d.run()
    assert code == 1 and "missing_order" in out
    assert d.do("resume", "--reason", "send was refused")[0] == 0
    assert reconcile.sent_orders(d.dir, "daily") == []
    assert d.run()[0] == 0


def test_liquidation_is_capped_at_what_the_book_itself_traded(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    d.broker.submit(OrderRequest("pick-daily-x-AAA", "AAA", Side.BUY, quantity=4.0))
    d.broker.simulate_fill("pick-daily-x-AAA")
    reconcile.note_sent(
        d.dir, "daily", OrderRequest("pick-daily-x-AAA", "AAA", Side.BUY, quantity=4.0), NOW
    )
    from tradepartner.picks import record

    record.note_opened(d.dir, "daily", "AAA", NOW)
    d.broker.apply_account(SetPosition("AAA", 10.0))  # 6 more came from elsewhere
    assert d.run()[0] == 0
    (o,) = d.broker.open_orders()
    assert (o.symbol, o.quantity) == ("AAA", 4.0)


def test_liquidation_refuses_while_the_strategy_window_is_open(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import patch

    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    with patch("tradepartner.picks.commands.open_window", return_value=object()):
        code, out = d.run()
    assert code == 1 and "open paper window" in out and d.broker.open_orders() == []


def test_a_void_retires_only_earlier_rows(tmp_path: Path) -> None:
    req = OrderRequest("o-1", "AAA", Side.BUY, notional=1.0)
    reconcile.note_sent(tmp_path, "daily", req, NOW)
    b = FakeBroker(clock=lambda: NOW, price_of=lambda s: 50.0, paper=True)
    assert reconcile.void_missing(b, tmp_path, "daily", NOW) == ["o-1"]
    assert reconcile.sent_orders(tmp_path, "daily") == []
    reconcile.note_sent(tmp_path, "daily", req, NOW)  # a real later send of the same id
    assert [s.client_order_id for s in reconcile.sent_orders(tmp_path, "daily")] == ["o-1"]


def test_liquidation_skips_a_name_whose_sign_the_book_does_not_share(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    d.broker.set_asset("AAA", Asset(True, True, "active", None, True, True, True))
    hold(d, "AAA", -3.0)
    d.broker.apply_account(SetPosition("AAA", 10.0))  # the account is long, the book short
    code, out = d.run()
    assert code == 0 and "not liquidating AAA" in out and d.broker.open_orders() == []


def test_liquidation_refuses_without_a_store_to_check_the_window(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    Path(settings.store.path).unlink()
    code, out = d.run()
    assert code == 1 and "no store" in out and d.broker.open_orders() == []
