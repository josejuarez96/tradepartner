"""`submit_supplied_orders`: the wrapper's entry point for a book whose targets are supplied."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tradepartner.adapters.broker import OrderRequest, Side
from tradepartner.adapters.fake_broker import FakeBroker
from tradepartner.execution.wrapper import SuppliedOrderError, submit_supplied_orders

NOW = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)


def broker(*, paper: bool = True) -> FakeBroker:
    return FakeBroker(
        clock=lambda: NOW,
        price_of=lambda s: 50.0,
        auto_fill=False,
        assets=FakeBroker.active_assets("AAA", "BBB"),
        paper=paper,
    )


def buy(sym: str, oid: str = "b1") -> OrderRequest:
    return OrderRequest(f"{oid}-{sym}", sym, Side.BUY, notional=500.0)


def sell(sym: str, qty: float, oid: str = "s1") -> OrderRequest:
    return OrderRequest(f"{oid}-{sym}", sym, Side.SELL, quantity=qty)


def send(
    b: FakeBroker, reqs: list[OrderRequest], held: dict[str, float] | None = None, cap: int = 5
):
    return submit_supplied_orders(
        b, reqs, positions=held or {}, max_orders=cap, quantity_decimals=9
    )


def test_sends_sells_first_and_is_idempotent() -> None:
    b = broker()
    b.submit(OrderRequest("seed", "BBB", Side.BUY, quantity=2.0))
    b.simulate_fill("seed")
    first = send(b, [buy("AAA"), sell("BBB", 2.0)], {"BBB": 2.0})
    assert [r.side for r, _ in first] == [Side.SELL, Side.BUY] and all(s for _, s in first)
    again = send(b, [buy("AAA"), sell("BBB", 2.0)], {"BBB": 2.0})
    assert not any(s for _, s in again) and len(b.open_orders()) == 2


@pytest.mark.parametrize(
    ("reqs", "held", "cap", "word"),
    [
        ([sell("AAA", 3.0)], {"AAA": 2.0}, 5, "within the holding"),
        ([sell("AAA", 1.0)], {}, 5, "within the holding"),
        ([buy("AAA"), buy("AAA", "b2")], {}, 5, "more than one"),
        ([buy("AAA"), buy("BBB")], {}, 1, "exceed the cap"),
        ([OrderRequest("x", "AAA", Side.BUY, quantity=1.0)], {}, 5, "by notional"),
    ],
)
def test_each_refusal_sends_nothing(
    reqs: list[OrderRequest], held: dict[str, float], cap: int, word: str
) -> None:
    b = broker()
    with pytest.raises(SuppliedOrderError, match=word):
        send(b, reqs, held, cap)
    assert b.open_orders() == []


def test_a_non_paper_broker_is_refused() -> None:
    b = broker(paper=False)
    with pytest.raises(SuppliedOrderError, match="paper"):
        send(b, [buy("AAA")])
    assert b.open_orders() == []


def test_a_non_positive_cap_refuses_every_order() -> None:
    b = broker()
    for cap in (0, -1):
        with pytest.raises(SuppliedOrderError, match="cap"):
            send(b, [buy("AAA")], cap=cap)
    assert b.open_orders() == []


def test_before_submit_runs_only_for_orders_actually_sent() -> None:
    b = broker()
    seen: list[str] = []
    submit_supplied_orders(
        b,
        [buy("AAA")],
        positions={},
        max_orders=5,
        quantity_decimals=9,
        before_submit=lambda r: seen.append(r.symbol),
    )
    submit_supplied_orders(
        b,
        [buy("AAA")],
        positions={},
        max_orders=5,
        quantity_decimals=9,
        before_submit=lambda r: seen.append("again"),
    )
    assert seen == ["AAA"]
    with pytest.raises(SuppliedOrderError):
        submit_supplied_orders(
            b,
            [buy("BBB")],
            positions={},
            max_orders=0,
            quantity_decimals=9,
            before_submit=lambda r: seen.append("refused"),
        )
    assert seen == ["AAA"]


def cover(sym: str, qty: float) -> OrderRequest:
    return OrderRequest(f"c1-{sym}", sym, Side.BUY, quantity=qty)


def test_liquidating_allows_a_cover_within_the_short_and_nothing_else() -> None:
    b = broker()
    sent = submit_supplied_orders(
        b, [cover("AAA", 3.0)], positions={"AAA": -3.0}, max_orders=5,
        quantity_decimals=9, liquidating=True,
    )  # fmt: skip
    assert [s for _, s in sent] == [True]
    for bad in (cover("AAA", 3.5), buy("AAA")):  # over the short; a notional buy
        with pytest.raises(SuppliedOrderError):
            submit_supplied_orders(
                broker(), [bad], positions={"AAA": -3.0}, max_orders=5,
                quantity_decimals=9, liquidating=True,
            )  # fmt: skip
    with pytest.raises(SuppliedOrderError):  # a long is no short to cover
        submit_supplied_orders(
            broker(), [cover("AAA", 1.0)], positions={"AAA": 2.0}, max_orders=5,
            quantity_decimals=9, liquidating=True,
        )  # fmt: skip


def test_a_cover_is_refused_without_liquidating() -> None:
    with pytest.raises(SuppliedOrderError, match="notional"):
        send(broker(), [cover("AAA", 1.0)], {"AAA": -1.0})
