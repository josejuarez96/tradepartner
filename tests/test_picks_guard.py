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


def row(kind: str, minutes: int = 0, book: str = "slow", **kw: object) -> dict[str, object]:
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
    assert not guard.derive(guard.rows(tmp_path, "slow"), GCFG).engaged
    assert guard.derive(guard.rows(tmp_path, "other"), GCFG).engaged


def test_append_needs_tz_aware_time(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        guard.append(tmp_path, "slow", "stop", datetime(2026, 12, 1), reason="x")  # noqa: DTZ001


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
        {"AAA": 10.5, "BBB": -3.0, "CCC": 0.0}, date(2026, 12, 7), "slow", 0
    )
    got = {(o.symbol, o.side): o.quantity for o in orders}
    assert got == {("AAA", Side.SELL): 10.0, ("BBB", Side.BUY): 3.0}
    again = guard.liquidation_orders({"AAA": 10.5, "BBB": -3.0}, date(2026, 12, 7), "slow", 0)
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

    def rows(self, book: str = "slow", sub: str = "") -> list[dict[str, object]]:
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
    assert reconcile.last_result(d.dir, "slow")["ok"] is True  # type: ignore[index]
    assert [s.symbol for s in reconcile.sent_orders(d.dir, "slow")] == ["AAA"]
    assert d.run()[0] == 0  # the same list again is "already sent", still allowed


def test_manual_stop_blocks_run_and_says_why_then_resume_releases(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    assert d.do("stop", "--book", "slow", "--reason", "owner is away")[0] == 0
    code, out = d.run()
    assert code == 1 and "ENGAGED (manual)" in out and "owner is away" in out
    assert d.broker.open_orders() == []
    assert d.run(send=False)[0] == 1  # a dry run is refused the same way
    assert d.do("resume", "--book", "slow", "--reason", "back")[0] == 0
    resumed = [r for r in d.rows() if r["type"] == "resume"]
    assert len(resumed) == 1 and resumed[0]["reason"] == "back" and resumed[0]["equity"] == 100000.0
    assert d.run()[0] == 0 and len(d.broker.open_orders()) == 1


def test_stop_and_resume_need_a_reason_and_resume_needs_an_engaged_switch(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    assert d.do("stop", "--book", "slow", "--reason", " ")[0] == 1
    code, out = d.do("resume", "--book", "slow", "--reason", "x")
    assert code == 1 and "not stopped" in out


def test_drawdown_engages_and_blocks(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="100000")
    guard.append(d.dir, "slow", "equity", NOW - timedelta(days=1), equity=200_000.0)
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
    reconcile.note_sent(d.dir, "slow", req, NOW)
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
    assert d.do("resume", "--book", "slow", "--reason", "accept the loss")[0] == 0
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
    guard.append(d.dir, "slow", "run_start", NOW - timedelta(hours=1), run_id="gone")
    code, out = d.run()
    assert code == 1 and "run_crashed" in out and "never ended" in out
    assert d.do("resume", "--book", "slow", "--reason", "looked")[0] == 0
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
    assert reconcile.last_result(d.dir, "slow")["ok"] is False  # type: ignore[index]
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
    assert len([r for r in [reconcile.last_result(d.dir, "slow")] if r]) == 1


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
    d.do("stop", "--book", "slow", "--reason", "pause")
    code, out = d.do("status")
    assert code == 0
    for word in ("equity $100,000.00", "cash $", "positions:", "ENGAGED (manual)", "pause"):
        assert word in out, out
    assert "last reconcile:" in out and "ok" in out and "last run: ok" in out


def test_a_second_books_records_never_affect_this_one(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    assert d.do("stop", "--book", "fast", "--reason", "x")[0] == 0
    guard.append(d.dir / "fast", "fast", "run_start", NOW, run_id="r")
    other = OrderRequest("fast-1", "ZZZ", Side.BUY, notional=1.0)
    reconcile.note_sent(d.dir / "fast", "fast", other, NOW)
    reconcile.note_sent(d.dir, "fast", other, NOW)  # even one filed in this book's folder
    code, out = d.run()  # book `slow`
    assert code == 0 and "sent buy AAA" in out, out
    assert d.do("reconcile")[0] == 0  # the other book's logged order is not this book's
    assert d.do("status")[1].count("kill switch: open") == 1
    assert "ENGAGED (manual)" in d.do("status", "--book", "fast")[1]
    assert d.do("resume", "--book", "fast", "--reason", "done")[0] == 0
    assert not guard.derive(d.rows("slow"), guard.GuardConfig()).engaged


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
    reconcile.note_sent(d.dir, "slow", OrderRequest("lost-1", "AAA", Side.BUY, notional=1.0), NOW)
    reconcile.note_sent(d.dir, "slow", OrderRequest("lost-1", "AAA", Side.BUY, notional=1.0), NOW)
    assert len(reconcile.sent_orders(d.dir, "slow")) == 1
    code, out = d.run()
    assert code == 1 and "missing_order" in out
    assert d.do("resume", "--book", "slow", "--reason", "send was refused")[0] == 0
    assert reconcile.sent_orders(d.dir, "slow") == []
    assert d.run()[0] == 0


def test_liquidation_is_capped_at_what_the_book_itself_traded(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    d.broker.submit(OrderRequest("pick-daily-x-AAA", "AAA", Side.BUY, quantity=4.0))
    d.broker.simulate_fill("pick-daily-x-AAA")
    reconcile.note_sent(
        d.dir, "slow", OrderRequest("pick-daily-x-AAA", "AAA", Side.BUY, quantity=4.0), NOW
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
    reconcile.note_sent(tmp_path, "slow", req, NOW)
    b = FakeBroker(clock=lambda: NOW, price_of=lambda s: 50.0, paper=True)
    assert reconcile.void_missing(b, tmp_path, "slow", NOW) == ["o-1"]
    assert reconcile.sent_orders(tmp_path, "slow") == []
    reconcile.note_sent(tmp_path, "slow", req, NOW)  # a real later send of the same id
    assert [s.client_order_id for s in reconcile.sent_orders(tmp_path, "slow")] == ["o-1"]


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


# --- shorts, splits, the chain --------------------------------------------


def shortable(d: Desk, *symbols: str) -> None:
    for sym in symbols:
        d.broker.set_asset(sym, Asset(True, True, "active", None, True, True, True))


def test_a_short_that_matches_the_book_reconciles_and_a_flip_or_loss_is_a_mismatch(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    shortable(d, "BBB")
    hold(d, "BBB", -4.0)
    assert d.do("reconcile")[0] == 0
    d.broker.apply_account(SetPosition("BBB", 4.0))  # long where the book is short
    code, out = d.do("reconcile")
    assert code == 1 and "quantity_mismatch BBB: broker holds 4, orders filled -4" in out
    assert d.do("resume", "--book", "slow", "--reason", "x")[0] == 0
    d.broker.apply_account(SetPosition("BBB", None))  # the short vanished
    assert "quantity_mismatch BBB" in d.do("reconcile")[1]


def test_check_is_sign_aware_for_shorts() -> None:
    sent = [Sent("s1", "BBB", Side.SELL, NOW)]
    sold = {"s1": _order("s1", "BBB", Side.SELL, 4.0, OrderStatus.FILLED)}
    fills = [_fill("s1", "BBB", Side.SELL, 4.0)]
    ok = reconcile.check(sent, sold, [], fills, {"BBB": -4.0}, 1e-6)
    assert ok == []
    bad = reconcile.check(sent, sold, [], fills, {"BBB": 4.0}, 1e-6)
    assert [b.kind for b in bad] == [reconcile.QUANTITY_MISMATCH]


def test_a_two_for_one_split_on_a_held_name_is_not_a_break() -> None:
    sent = [Sent("o1", "AAA", Side.BUY, NOW)]
    orders = {"o1": _order("o1", "AAA", Side.BUY, 10.0, OrderStatus.FILLED)}
    fills = [_fill("o1", "AAA", Side.BUY, 10.0)]
    ex = NOW.date() + timedelta(days=3)
    on_after = ex + timedelta(days=1)
    splits = {"AAA": [(ex, 2.0)]}
    args = (sent, orders, [], fills, {"AAA": 20.0}, 1e-6)
    assert reconcile.check(*args, splits=splits, on=on_after) == []
    # before the ex-date the old count is expected; a wrong count is still a break
    assert reconcile.check(*args, splits=splits, on=NOW.date())
    assert reconcile.check(sent, orders, [], fills, {"AAA": 10.0}, 1e-6, splits, on_after)
    # a split that went ex before the fill does not scale it
    assert (
        reconcile.check(
            sent,
            orders,
            [],
            fills,
            {"AAA": 10.0},
            1e-6,
            {"AAA": [(NOW.date() - timedelta(days=1), 2.0)]},
            on_after,
        )
        == []
    )


def test_split_from_the_store_is_applied_by_the_run(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC as _UTC

    import duckdb

    d = make_desk(settings, tmp_path, monkeypatch)
    hold(d, "AAA", 10.0)
    ex = NOW.date() + timedelta(days=1)
    d.now = datetime(ex.year, ex.month, ex.day, 14, 0, tzinfo=_UTC)
    d.broker.apply_account(SetPosition("AAA", 20.0))
    assert d.do("reconcile")[0] == 1  # no split stored: a break
    assert d.do("resume", "--book", "slow", "--reason", "x")[0] == 0
    with duckdb.connect(settings.store.path) as conn:
        cols = [r[0] for r in conn.execute("DESCRIBE corporate_actions").fetchall()]
        assert "ratio_or_amount" in cols
        sid = "AAA"
        stamp = datetime(2026, 12, 1, tzinfo=_UTC)
        row = {
            "security_id": sid,
            "action_type": "split",
            "ex_date": ex,
            "ratio_or_amount": 2.0,
            "known_at": stamp,
            "ingested_at": stamp,
            "source": "x",
            "provenance": "action",
        }
        have = {c: row[c] for c in cols if c in row}
        marks = ", ".join("?" * len(have))
        conn.execute(
            f"INSERT INTO corporate_actions ({', '.join(have)}) VALUES ({marks})",
            list(have.values()),
        )
    code, out = d.do("reconcile")
    assert code == 0, out


def test_the_guard_record_is_hash_chained(tmp_path: Path) -> None:
    guard.append(tmp_path, "slow", "equity", T0, equity=100.0)
    guard.append(tmp_path, "slow", "stop", T0, reason="x")
    assert len(guard.rows(tmp_path, "slow")) == 2
    path = tmp_path / guard.GUARD
    lines = path.read_text().splitlines()
    path.write_text(lines[0].replace("100.0", "999.0") + "\n" + lines[1] + "\n")
    with pytest.raises(guard.GuardError):
        guard.rows(tmp_path, "slow")
    path.write_text(lines[1] + "\n" + lines[0] + "\n")  # reordered
    with pytest.raises(guard.GuardError):
        guard.rows(tmp_path, "slow")
    path.write_text(lines[0] + "\n")  # a stop cut off: the head still verifies
    assert len(guard.rows(tmp_path, "slow")) == 1


def test_a_tampered_record_refuses_the_run(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    assert d.run()[0] == 0
    path = d.dir / guard.GUARD
    path.write_text(path.read_text().replace("100000.0", "1.0", 1))
    code, out = d.run()
    assert code == 1 and "does not verify" in out and len(d.broker.open_orders()) == 1


def test_a_hard_loss_covers_shorts_and_sells_longs(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    shortable(d, "BBB")
    hold(d, "BBB", -4.0)
    hold(d, "AAA", 10.0)
    r = CliRunner().invoke(d.app, ["picks", "run", "--file", str(d.file), "--no-dry-run"])
    assert r.exit_code == 0, r.output
    got = {(o.symbol, o.side): o.quantity for o in d.broker.open_orders()}
    assert got == {("BBB", Side.BUY): 4.0, ("AAA", Side.SELL): 10.0}


def test_stop_and_resume_name_their_book(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    assert d.do("stop", "--reason", "x")[0] != 0  # no --book: refused, nothing halted by guess
    assert d.do("resume", "--reason", "x")[0] != 0


def test_concurrent_appends_keep_one_chain(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    def add(i: int) -> None:
        guard.append(tmp_path, "slow", "equity", T0, equity=100.0 + i)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(add, range(40)))
    assert len(guard.rows(tmp_path, "slow")) == 40


def test_a_late_evening_fill_counts_splits_by_the_new_york_date() -> None:
    from datetime import date

    from tradepartner.picks.reconcile import _split_factor

    # filled Wed 21:00 ET (Thu 02:00 UTC); the split goes ex Thu: the fill is before it
    filled = datetime(2026, 12, 3, 2, tzinfo=UTC)
    factor = _split_factor({"AAA": [(date(2026, 12, 3), 2.0)]}, "AAA", filled, date(2026, 12, 3))
    assert factor == 2.0


# --- Greptile P1s on #3774 ----------------------------------------------------


def test_a_stop_during_a_run_stops_the_remaining_orders(tmp_path: Path) -> None:
    from test_picks import CFG, MON, RISK

    from tradepartner.picks.commands import send_orders
    from tradepartner.picks.rules import Refused, parse_pick_file, plan_orders

    broker = FakeBroker(
        clock=lambda: NOW,
        price_of=lambda s: 50.0,
        auto_fill=False,
        assets=FakeBroker.active_assets("AAA", "BBB"),
        paper=True,
    )
    picks = parse_pick_file(listing("AAA,0.05,x", "BBB,0.05,y"))
    orders = plan_orders(
        picks, {}, {"AAA": 50.0, "BBB": 50.0}, 100_000.0, 100_000.0, RISK, CFG, 9, MON
    )
    assert len(orders) == 2
    guard.append(tmp_path, "slow", "run_start", NOW, run_id="r1")
    calls: list[int] = []

    def clock() -> datetime:
        calls.append(1)
        if len(calls) == 2:  # the owner stops the book between the two sends
            guard.append(tmp_path, "slow", "stop", NOW, reason="owner")
        return NOW

    with pytest.raises(Refused, match="kill switch"):
        send_orders(
            broker,
            orders,
            tmp_path,
            NOW,
            "daily",
            dry_run=False,
            positions={},
            max_orders=5,
            clock=clock,
            stop_at=NOW + timedelta(hours=1),
            book="slow",
            run_id="r1",
        )
    assert [o.symbol for o in broker.open_orders()] == ["AAA"]


def test_a_stopped_book_still_liquidates_on_a_hard_loss(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    assert d.do("stop", "--book", "slow", "--reason", "away")[0] == 0
    code, out = d.run()
    assert code == 0 and "liquidate sell AAA 10.0" in out, out
    assert guard.derive(d.rows(), guard.GuardConfig()).cause == guard.HARD_LOSS
    (o,) = d.broker.open_orders()
    assert (o.symbol, o.side) == ("AAA", Side.SELL)


def test_a_stopped_book_without_a_hard_loss_stays_refused(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    hold(d, "AAA", 10.0)
    assert d.do("stop", "--book", "slow", "--reason", "away")[0] == 0
    code, out = d.run()
    assert code == 1 and "ENGAGED (manual)" in out and d.broker.open_orders() == []


def test_a_cancelled_liquidation_is_retried_with_a_new_recorded_id(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    assert d.run()[0] == 0
    (first,) = d.broker.open_orders()
    d.broker.cancel(first.client_order_id)
    code, out = d.run()  # same day: the old id is terminal, the position is still open
    assert code == 0, out
    (second,) = d.broker.open_orders()
    assert second.client_order_id != first.client_order_id and second.quantity == 10.0
    ids = {s.client_order_id for s in reconcile.sent_orders(d.dir, "slow")}
    assert second.client_order_id in ids
    assert d.run()[0] == 0 and len(d.broker.open_orders()) == 1  # an open one is not doubled


def test_holdings_with_no_order_log_are_refused_with_a_clear_message(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.picks import record

    d = make_desk(settings, tmp_path, monkeypatch)
    d.broker.apply_account(SetPosition("AAA", 10.0))
    record.note_opened(d.dir, "daily", "AAA", NOW)  # opened before the order log existed
    code, out = d.run()
    assert code == 1 and "before the order log" in out and "AAA" in out, out
    assert d.broker.open_orders() == []
    assert not guard.derive(d.rows(), guard.GuardConfig()).engaged  # no switch to release


def test_a_filled_liquidation_is_never_retried(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.picks.commands import _closed_attempts

    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    assert d.run()[0] == 0
    (first,) = d.broker.open_orders()
    d.broker.simulate_fill(first.client_order_id)  # filled after the holdings read
    assert _closed_attempts(d.broker, NOW, "slow", "AAA", 10.0, 0) == 0


def test_a_dry_run_on_a_stopped_book_writes_no_engage_row(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    assert d.do("stop", "--book", "slow", "--reason", "away")[0] == 0
    before = len(d.rows())
    assert d.run(send=False)[0] == 0
    assert len(d.rows()) == before


def _fail_closes(d: Desk, sym: str, qty: float, n: int) -> None:
    """The broker ended `n` of today's liquidation orders for `sym` without closing it."""
    for i in range(n):
        (probe,) = guard.liquidation_orders({sym: qty}, NOW.date(), "slow", 0, {sym: i})
        d.broker.submit(probe)
        d.broker.cancel(probe.client_order_id)


def test_a_name_at_the_attempt_cap_is_skipped_and_the_others_are_liquidated(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.discovery import nightly

    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    d.broker.set_asset("BBB", Asset(True, True, "active", None, True, True, True))
    hold(d, "BBB", -4.0)
    _fail_closes(d, "AAA", 10.0, 20)
    code, out = d.run()
    assert code == 0, out
    assert "ATTENTION" in out and "AAA" in out and "20 liquidation orders" in out
    assert {(o.symbol, o.side) for o in d.broker.open_orders()} == {("BBB", Side.BUY)}
    caps = [r for r in d.rows() if r["type"] == "liq_capped"]
    assert [r["symbol"] for r in caps] == ["AAA"]
    assert guard.derive(d.rows(), guard.GuardConfig()).cause == guard.HARD_LOSS  # still engaged
    # a repeat run does not append the same item again, and `discovery status` shows it
    assert d.run()[0] == 0
    assert len([r for r in d.rows() if r["type"] == "liq_capped"]) == 1
    s = settings
    with pytest.raises(RuntimeError, match=r"ATTENTION.*AAA"):
        nightly._guard_step(s, "slow")


def test_a_resume_clears_the_capped_names(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    _fail_closes(d, "AAA", 10.0, 20)
    assert d.run()[0] == 0
    assert guard.capped_symbols(d.rows()) == ["AAA"]
    assert d.do("resume", "--book", "slow", "--reason", "closed by hand")[0] == 0
    assert guard.capped_symbols(d.rows()) == []


def test_nineteen_failed_closes_still_retry(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    _fail_closes(d, "AAA", 10.0, 19)
    code, out = d.run()
    assert code == 0 and "ATTENTION" not in out, out
    assert [o.symbol for o in d.broker.open_orders()] == ["AAA"]
    assert guard.capped_symbols(d.rows()) == []


def test_a_capped_name_stays_skipped_on_a_later_day_and_a_dry_run_records_nothing(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    _fail_closes(d, "AAA", 10.0, 20)
    assert d.run(send=False)[0] == 0
    assert guard.capped_symbols(d.rows()) == []  # a dry run writes nothing
    assert d.run()[0] == 0
    d.now = NOW + timedelta(days=1)  # a new day would reset the attempt count
    d.broker.clock = lambda: d.now  # type: ignore[assignment]
    code, out = d.run()
    assert code == 0 and "ATTENTION AAA" in out and d.broker.open_orders() == []
    assert len([r for r in d.rows() if r["type"] == "liq_capped"]) == 1


def test_a_capped_name_and_a_reconcile_break_are_both_shown(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.discovery import nightly

    d = make_desk(settings, tmp_path, monkeypatch)
    guard.append(d.dir, "slow", "liq_capped", NOW, symbol="AAA", attempts=20)
    row: dict[str, object] = {
        "book": "slow", "at": NOW.isoformat(), "ok": False, "orders_checked": 1,
        "breaks": [["qty", "BBB", "off"]],
    }  # fmt: skip
    reconcile._append(d.dir / reconcile.RESULTS, row)
    with pytest.raises(RuntimeError) as err:
        nightly._guard_step(settings, "slow")
    assert "AAA" in str(err.value) and "1 break" in str(err.value)


# --- guard events alert (#3940) ----------------------------------------------


@pytest.fixture(autouse=True)
def no_macos(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """No real macOS notification from any test here; the messages it would have shown."""
    from tradepartner.execution.alerts import Alerter

    shown: list[str] = []
    monkeypatch.setattr(Alerter, "_macos", lambda self, kind, message: shown.append(message))
    return shown


def _guard_alerts(settings: Settings) -> list[tuple[str, str, str]]:
    import duckdb

    with duckdb.connect(settings.store.path, read_only=True) as conn:
        return conn.execute(
            "SELECT kind, book_id, message FROM alerts WHERE kind = 'pick_guard' ORDER BY alert_id"
        ).fetchall()


def _store_deliveries(settings: Settings) -> int:
    import duckdb

    with duckdb.connect(settings.store.path, read_only=True) as conn:
        row = conn.execute(
            "SELECT count(*) FROM alert_deliveries d JOIN alerts a USING (alert_id) "
            "WHERE a.kind = 'pick_guard' AND d.channel = 'store' AND d.ok"
        ).fetchone()
        return int(row[0]) if row else 0


def test_a_drawdown_engage_writes_an_alert_and_a_store_delivery(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_macos: list[str]
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="100000")
    guard.append(d.dir, "slow", "equity", NOW - timedelta(days=1), equity=200_000.0)
    assert d.run()[0] == 1
    alerts = _guard_alerts(settings)
    assert len(alerts) == 1 and alerts[0][1] == "picksslow"
    assert "kill switch ENGAGED (drawdown)" in alerts[0][2]
    assert _store_deliveries(settings) == 1 and len(no_macos) == 1
    assert d.run()[0] == 1 and len(_guard_alerts(settings)) == 1  # a refusal is no new engage


def test_stop_and_resume_each_alert_and_a_second_engage_the_same_day_alerts_again(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_macos: list[str]
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    assert d.do("stop", "--book", "slow", "--reason", "owner is away")[0] == 0
    assert d.do("resume", "--book", "slow", "--reason", "back")[0] == 0
    assert d.do("stop", "--book", "slow", "--reason", "again")[0] == 0
    messages = [m for _, _, m in _guard_alerts(settings)]
    assert len(messages) == 3, messages
    assert "stopped by hand: owner is away" in messages[0]
    assert "resumed (manual released): back" in messages[1]
    assert "stopped by hand: again" in messages[2]


def test_a_failed_real_run_engage_alerts_and_a_dry_run_does_not(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_macos: list[str]
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch)
    d.file.write_text(listing("ZZZ,0.05,x"))  # not tradable: the run is refused
    assert d.run(send=False)[0] == 1 and _guard_alerts(settings) == []
    assert d.run()[0] == 1
    alerts = _guard_alerts(settings)
    assert len(alerts) == 1 and "ENGAGED (run_failed)" in alerts[0][2]


def test_a_hard_loss_alerts_the_engage_and_the_liquidation_but_a_dry_run_only_the_engage(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_macos: list[str]
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    assert d.run(send=False)[0] == 0
    messages = [m for _, _, m in _guard_alerts(settings)]
    assert len(messages) == 1 and "ENGAGED (hard_loss)" in messages[0]  # the row is real
    assert d.run()[0] == 0
    messages = [m for _, _, m in _guard_alerts(settings)]
    assert len(messages) == 2 and "liquidation sent, 1 order(s): sell AAA 10.0" in messages[1]


def test_an_alert_failure_never_blocks_a_stop_or_the_liquidation(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_macos: list[str]
) -> None:
    from tradepartner.execution import alerts

    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)

    def broken(*a: object, **k: object) -> str:
        raise RuntimeError("alert path broken")

    monkeypatch.setattr(guard, "raise_alert", broken)
    monkeypatch.setattr(alerts.Alerter, "write", broken)
    code, out = d.run()
    assert code == 0 and "liquidate sell AAA 10.0" in out, out
    assert {o.symbol for o in d.broker.open_orders()} == {"AAA"}
    assert d.do("stop", "--book", "slow", "--reason", "x")[0] == 0
    assert d.rows()[-1]["type"] == "stop"


def test_a_missing_or_unmigrated_store_still_delivers_through_the_other_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_macos: list[str]
) -> None:
    s = Settings(_env_file=None, store={"path": str(tmp_path / "none.duckdb")})
    line = guard.notify(s, "slow", NOW, "pick book slow: stopped by hand: x")
    assert line.startswith("delivered without the store (no store file) via macos")
    assert no_macos == ["pick book slow: stopped by hand: x"]
    assert not (tmp_path / "none.duckdb").exists()  # never creates a store for an alert
    import duckdb

    duckdb.connect(str(tmp_path / "bare.duckdb")).close()  # a store with no journal tables
    bare = Settings(_env_file=None, store={"path": str(tmp_path / "bare.duckdb")})
    line = guard.notify(bare, "slow", NOW, "m")
    assert line.startswith("delivered without the store (store write failed:"), line


def test_the_liquidation_alert_comes_after_the_orders_are_sent(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = make_desk(settings, tmp_path, monkeypatch, PICKS_GUARD_START_CAPITAL="150000")
    hold(d, "AAA", 10.0)
    seen: list[tuple[str, int]] = []
    real = guard.notify

    def spy(s: Settings, book: str, at: datetime, message: str) -> str:
        seen.append((message, len(d.broker.open_orders())))
        return real(s, book, at, message)

    monkeypatch.setattr(guard, "notify", spy)
    assert d.run()[0] == 0
    liq = [(m, n) for m, n in seen if "liquidation" in m]
    assert len(liq) == 1 and liq[0][1] == 1 and "liquidation sent" in liq[0][0]
