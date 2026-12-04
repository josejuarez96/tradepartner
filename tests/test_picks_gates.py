"""Pick-book gaps from #3794: the short cap on held value after orders, and every
order path of a pick book passing the guard."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from test_picks import MON, NOW, RISK, SHORT_OK, fast_cfg, listing

from tradepartner.adapters.broker import Side
from tradepartner.adapters.fake_broker import FakeBroker
from tradepartner.picks import commands, guard
from tradepartner.picks.rules import PlannedOrder, parse_pick_file, plan_orders
from tradepartner.picks.rules import Refused as PicksRefused

EQUITY = 100_000.0
CAP = RISK.max_short_weight * EQUITY  # 5000


def plan(rows: str, positions: dict[str, float], prices: dict[str, float]) -> list[PlannedOrder]:
    return plan_orders(
        parse_pick_file(listing(*rows.split(";"))),
        positions, prices, EQUITY, EQUITY, RISK, fast_cfg(), 9, MON,
    )  # fmt: skip


def short_after(
    orders: list[PlannedOrder], positions: dict[str, float], sym: str, price: float
) -> float:
    qty = positions.get(sym, 0.0)
    for o in orders:
        if o.request.symbol == sym:
            qty += (o.request.quantity or 0.0) * (1 if o.request.side is Side.BUY else -1)
    return -qty * price


def test_a_short_that_grew_past_the_cap_is_covered_to_the_cap() -> None:
    # 100 sh at $60 = 6000 held; list asks the 5% cap (5000). Rounding the cover down
    # (16 sh) would leave 84 sh = 5040 over the cap; it must be covered to 83 sh or fewer.
    positions = {"AAA": -100.0}
    orders = plan("AAA,-0.05,x", positions, {"AAA": 60.0})
    assert short_after(orders, positions, "AAA", 60.0) <= CAP


def test_a_short_a_little_over_the_cap_is_covered_even_under_the_order_floor() -> None:
    # 5000.50 held is 0.50 over the cap: under min_order_notional ($1), yet over the cap
    positions = {"AAA": -100.0}
    orders = plan("AAA,-0.05,x", positions, {"AAA": 50.005})
    assert short_after(orders, positions, "AAA", 50.005) <= CAP


def test_an_open_is_held_to_the_cap_even_when_the_list_tolerance_lets_a_hair_over() -> None:
    orders = plan("AAA,-0.0500000001,x", {}, {"AAA": 50.0})
    assert short_after(orders, {}, "AAA", 50.0) <= CAP


def test_a_short_under_the_cap_keeps_the_old_whole_share_trim() -> None:
    positions = {"BBB": -100.0}
    orders = plan("BBB,-0.025,x", positions, {"BBB": 50.0})
    assert [o.request.quantity for o in orders] == [50.0]


def test_the_held_value_check_refuses_a_plan_that_would_leave_a_short_over_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the final check is independent of the sizing: break the sizing, it still refuses
    import tradepartner.picks.rules as rules

    monkeypatch.setattr(rules, "_whole", lambda v: float(int(v) + 1000))
    with pytest.raises(ValueError, match="max_short_weight"):
        plan("AAA,-0.05,x", {}, {"AAA": 50.0})


# --- every order path ------------------------------------------------------


def test_a_real_send_without_a_guarded_run_is_refused(tmp_path: Path) -> None:
    orders = plan("AAA,-0.05,x", {}, {"AAA": 50.0})
    broker = FakeBroker(clock=lambda: NOW, price_of=lambda s: 50.0, paper=True)
    with pytest.raises(PicksRefused, match="guard"):
        commands.send_orders(
            broker, orders, tmp_path, NOW, "main",
            dry_run=False, positions={}, max_orders=10, allow_short=True, book="fast",
            run_id=None,
        )  # fmt: skip


SRC = Path(__file__).resolve().parents[1] / "src" / "tradepartner"
SENDERS = {"submit", "submit_order", "submit_supplied_orders", "send_orders"}
# every module that calls an order-sending function, and why it is not a way around the
# pick guard. A new file here needs the same review (#3794).
KNOWN = {
    # the strategy book's wrapper: the only caller of Broker.submit for strategy books;
    # its books keep a journal window, `paper start` refuses a non-flat account
    "execution/wrapper.py": "strategy wrapper (journal window, flat-account start)",
    # the broker adapter's own implementation of Broker.submit
    "adapters/alpaca_broker.py": "adapter implementation",
    "adapters/alpaca_trading_raw.py": "adapter implementation",
    # fixture recorder: refuses a non-flat account, never writes a pick-book record
    "cli_record.py": "fixture recorder (refuses a non-flat account)",
    # the guarded pick path: run_picks -> _gate -> _run -> send_orders / _liquidate
    "picks/commands.py": "the guarded pick run",
    # the exits-only run (#3941): `manage_book` -> `guarded_run` -> `_manage` -> send_orders,
    # full closes only, under the same guard and run lock as `picks run`
    "picks/manage.py": "the guarded exits-only run",
    # a local `submit` that appends an override row to the store; no broker is involved
    "dashboard/override_page.py": "override row writer, no broker",
}


def _callers() -> set[str]:
    found: set[str] = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if name in SENDERS:
                    found.add(path.relative_to(SRC).as_posix())
    return found


def test_only_known_modules_can_send_an_order() -> None:
    assert _callers() <= set(KNOWN), sorted(_callers() - set(KNOWN))


def test_the_pick_modules_send_only_from_commands() -> None:
    # guard_cmd (stop/resume/reconcile), pack_cmd and the dashboard never send
    pick_callers = {c for c in _callers() if c.startswith("picks/")}
    assert pick_callers == {"picks/commands.py", "picks/manage.py"}


def test_commands_sends_only_through_the_guarded_run() -> None:
    tree = ast.parse((SRC / "picks" / "commands.py").read_text(encoding="utf-8"))
    callers: dict[str, set[str]] = {}
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if name in {"send_orders", "submit_supplied_orders", "_run", "_liquidate"}:
                    callers.setdefault(name, set()).add(fn.name)
    assert callers["send_orders"] == {"_run"}
    # `_run` is called only by the `body` that `run_picks` hands to `guarded_run`
    assert callers["_run"] == {"run_picks", "body"}
    assert _passes_body_to_guarded_run(tree, "run_picks")
    assert callers["_liquidate"] == {"_gate"}
    assert callers["submit_supplied_orders"] == {"_liquidate", "send_orders"}


def _passes_body_to_guarded_run(tree: ast.Module, outer: str) -> bool:
    """`outer` defines a nested `body` and its only call that takes it is `guarded_run`."""
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == outer)
    nested = {n.name for n in fn.body if isinstance(n, ast.FunctionDef)}
    takers = {
        getattr(n.func, "id", getattr(n.func, "attr", ""))
        for n in ast.walk(fn)
        if isinstance(n, ast.Call) and any(isinstance(a, ast.Name) and a.id == "body"
                                           for a in n.args)
    }  # fmt: skip
    return nested == {"body"} and takers == {"guarded_run"}


def test_manage_sends_only_through_the_guarded_run() -> None:
    tree = ast.parse((SRC / "picks" / "manage.py").read_text(encoding="utf-8"))
    callers: dict[str, set[str]] = {}
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if name in SENDERS | {"_manage"}:
                    callers.setdefault(name, set()).add(fn.name)
    assert callers == {"send_orders": {"_manage"}, "_manage": {"manage_book", "body"}}
    assert _passes_body_to_guarded_run(tree, "manage_book")


def _send(tmp_path: Path, run_id: str) -> None:
    commands.send_orders(
        FakeBroker(
            clock=lambda: NOW, price_of=lambda s: 50.0, paper=True, assets={"AAA": SHORT_OK}
        ),
        plan("AAA,-0.05,x", {}, {"AAA": 50.0}), tmp_path, NOW, "main",
        dry_run=False, positions={}, max_orders=10, allow_short=True, book="fast",
        run_id=run_id,
    )  # fmt: skip


def test_a_run_id_the_guard_never_started_is_refused(tmp_path: Path) -> None:
    with pytest.raises(PicksRefused, match="not an open guarded run"):
        _send(tmp_path, "made-up")  # empty guard record
    guard.append(tmp_path, "fast", "run_start", NOW, run_id="other")
    with pytest.raises(PicksRefused, match="not an open guarded run"):
        _send(tmp_path, "made-up")  # a different run is open, not this one


def test_a_run_that_already_ended_cannot_send(tmp_path: Path) -> None:
    guard.append(tmp_path, "fast", "run_start", NOW, run_id="r1")
    guard.append(tmp_path, "fast", "run_end", NOW, outcome="ok")
    with pytest.raises(PicksRefused, match="not an open guarded run"):
        _send(tmp_path, "r1")


def test_an_open_run_sends(tmp_path: Path) -> None:
    guard.append(tmp_path, "fast", "run_start", NOW, run_id="r1")
    _send(tmp_path, "r1")
