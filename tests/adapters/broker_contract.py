"""Broker contract harnesses: a small protocol both `FakeBroker` and
`AlpacaBroker` test fixtures implement so the same contract cases run on
both (issue #3627).
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

import requests
from requests.adapters import HTTPAdapter

from tradepartner.adapters.alpaca_broker import AlpacaBroker
from tradepartner.adapters.alpaca_trading_raw import AlpacaTradingRaw
from tradepartner.adapters.broker import Broker, OrderRequest, Side
from tradepartner.adapters.fake_broker import Accept, FakeBroker
from tradepartner.config import Settings

Responder = Callable[[requests.PreparedRequest], tuple[int, Any]]

PAPER = Path(__file__).resolve().parents[1] / "fixtures" / "alpaca" / "paper"
PAPER_URL = "https://paper-api.alpaca.markets/v2/"
PAPER_KEY = "PKPAPERFAKE1234567890"
PAPER_SECRET = "paperSecretFake1234567890abcdefghij"
DATA_KEY = "AKDATAFAKE1234567890"
DATA_SECRET = "dataSecretFake1234567890abcdef"
NOW = datetime(2026, 10, 8, 15, 11, tzinfo=UTC)


def _load(name: str) -> Any:
    return json.loads((PAPER / f"{name}.json").read_text())


def _settings(**alpaca: Any) -> Settings:
    values: dict[str, Any] = {
        "alpaca_paper_api_key": PAPER_KEY,
        "alpaca_paper_api_secret": PAPER_SECRET,
        "alpaca_api_key": DATA_KEY,
        "alpaca_api_secret": DATA_SECRET,
    }
    values.update(alpaca)
    return Settings(_env_file=None, **values)


class FakeClock:
    """Pacing clock: nothing sleeps for real."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def __call__(self) -> datetime:
        return NOW + timedelta(seconds=len(self.sleeps))


class Recorded(HTTPAdapter):
    """Serves routed responses and records every request sent."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[requests.PreparedRequest] = []
        self.routes: list[tuple[str, re.Pattern[str], Responder]] = []

    def route(self, method: str, path: str, responder: Responder) -> None:
        self.routes.insert(0, (method, re.compile(path), responder))

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        self.sent.append(request)
        path = urlsplit(request.url or "").path
        for method, pattern, fn in self.routes:
            if request.method == method and pattern.fullmatch(path):
                status, body = fn(request)
                break
        else:
            status, body = 404, {"code": 40410000, "message": "not routed"}
        response = requests.Response()
        response.status_code = status
        response._content = b"" if body is None else json.dumps(body).encode()
        response.headers["Content-Type"] = "application/json"
        response.url = request.url or ""
        response.request = request
        return response


def _by_client_id(orders: dict[str, Any]) -> Callable[[requests.PreparedRequest], tuple[int, Any]]:
    """`GET /v2/orders:by_client_order_id` over `orders` (404 when absent)."""

    def respond(request: requests.PreparedRequest) -> tuple[int, Any]:
        coid = parse_qs(urlsplit(request.url or "").query)["client_order_id"][0]
        if coid in orders:
            return 200, orders[coid]
        return 404, {"code": 40410000, "message": "order not found"}

    return respond


def _by_id(orders: dict[str, Any]) -> Callable[[requests.PreparedRequest], tuple[int, Any]]:
    def respond(request: requests.PreparedRequest) -> tuple[int, Any]:
        order_id = urlsplit(request.url or "").path.rsplit("/", 1)[1]
        if order_id in orders:
            return 200, orders[order_id]
        return 404, {"code": 40410000, "message": "order not found"}

    return respond


def _recorded_orders() -> list[dict[str, Any]]:
    """Every order payload in the recordings, in file order."""
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if "client_order_id" in node and "status" in node:
                found.append(node)
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for path in sorted(PAPER.glob("*.json")):
        walk(json.loads(path.read_text()))
    return found


def _final_orders() -> dict[str, dict[str, Any]]:
    """The last recorded payload of each broker order id."""
    return {order["id"]: order for order in _recorded_orders()}


class Harness(Protocol):
    """A minimal protocol both harnesses implement."""

    broker: Broker

    def open_order(self) -> OrderRequest:
        """A request the broker will hold open (accepted, unfilled)."""

    def filled_order(self) -> OrderRequest:
        """A request the broker will have filled when read back."""

    def two_fills(self) -> tuple[str, str]:
        """Arranges two fills; returns their client_order_ids, oldest first."""


class FakeHarness:
    """`FakeBroker` harness using `simulate_fill` / `script`."""

    def __init__(self) -> None:
        self._clock = FakeClock()
        self.broker = FakeBroker(
            assets=FakeBroker.active_assets("KO"),
            clock=self._clock,
            price_of=lambda _s: 100.0,
            auto_fill=False,
            account_id="PA1",
        )
        # Script an open resting order and a filled order
        self.broker.script(Accept(), client_order_id="co-open")  # stays ACCEPTED
        self.broker.script(Accept(), client_order_id="co-filled")  # will fill via simulate_fill

    def open_order(self) -> OrderRequest:
        return OrderRequest(
            client_order_id="co-open",
            symbol="KO",
            side=Side.BUY,
            quantity=1,
            position_intent="buy_to_open",
        )

    def filled_order(self) -> OrderRequest:
        return OrderRequest(
            client_order_id="co-filled",
            symbol="KO",
            side=Side.BUY,
            quantity=1,
            position_intent="buy_to_open",
        )

    def two_fills(self) -> tuple[str, str]:
        # Submit first order, fill it
        self.broker.submit(self.filled_order())
        self.broker.simulate_fill("co-filled")
        first_id = "co-filled"
        # Submit second order, fill it
        self.broker.script(Accept(), client_order_id="co-filled-2")
        second_request = OrderRequest(
            client_order_id="co-filled-2",
            symbol="KO",
            side=Side.BUY,
            quantity=1,
            position_intent="buy_to_open",
        )
        self.broker.submit(second_request)
        self.broker.simulate_fill("co-filled-2")
        return (first_id, "co-filled-2")


class AlpacaHarness:
    """`AlpacaBroker` harness driven only by recorded payloads."""

    def __init__(self) -> None:
        self._clock = FakeClock()
        raw = AlpacaTradingRaw(_settings(), clock=self._clock)
        self._http = Recorded()
        raw._client._session.mount("https://", self._http)
        self.broker = AlpacaBroker(_settings(), self._clock, client=raw, book_id="main")
        self._setup_routes()

    def _setup_routes(self) -> None:
        # Order lookup by client_order_id - return 404 for test IDs, recorded
        # data for fixture IDs
        recorded_orders = {o["client_order_id"]: o for o in _recorded_orders()}
        self._http.route(
            "GET",
            "/v2/orders:by_client_order_id",
            self._handle_get_by_client_id(recorded_orders),
        )

        # Order lookup by broker order id
        self._http.route("GET", "/v2/orders/[^/]+", self._handle_get_by_id())

        # POST /v2/orders for submit - we need to handle duplicate detection
        self._http.route("POST", "/v2/orders", self._handle_submit)

        # DELETE /v2/orders/<id> for cancel
        self._http.route("DELETE", "/v2/orders/[^/]+", self._handle_cancel)

        # GET /v2/orders for open_orders
        self._http.route("GET", "/v2/orders", self._handle_open_orders)

        # GET /v2/account/activities/FILL for fills
        self._http.route(
            "GET",
            "/v2/account/activities/FILL",
            lambda _r: (200, _load("fill_activities")),
        )

        # GET /v2/account/activities for cash_activities
        self._http.route(
            "GET",
            "/v2/account/activities",
            lambda _r: (200, _load("cash_activities")),
        )

        # GET /v2/positions for positions
        self._http.route("GET", "/v2/positions", (200, _load("positions_after")))

        # GET /v2/account for account
        self._http.route("GET", "/v2/account", (200, _load("account_after")))

        # GET /v2/assets/KO for assets
        self._http.route("GET", "/v2/assets/KO", (200, _load("assets")[0]))

        # Track submitted orders for duplicate detection
        self._submitted_orders: dict[str, dict[str, Any]] = {}
        self._order_counter = 0

    def _handle_get_by_client_id(self, recorded_orders: dict[str, Any]) -> Responder:
        def respond(request: requests.PreparedRequest) -> tuple[int, Any]:
            coid = parse_qs(urlsplit(request.url or "").query)["client_order_id"][0]
            # Return submitted test orders first
            if coid in self._submitted_orders:
                return 200, self._submitted_orders[coid]
            # Return 404 for other test client_order_ids (not in recordings)
            if coid in {"pos-buy", "pos-sell"}:
                return 404, {"code": 40410000, "message": "order not found"}
            # Otherwise return recorded data
            if coid in recorded_orders:
                return 200, recorded_orders[coid]
            return 404, {"code": 40410000, "message": "order not found"}

        return respond

    def _handle_get_by_id(self) -> Callable[[requests.PreparedRequest], tuple[int, Any]]:
        def respond(request: requests.PreparedRequest) -> tuple[int, Any]:
            order_id = urlsplit(request.url or "").path.rsplit("/", 1)[1]
            # Check submitted orders
            for order in self._submitted_orders.values():
                if order.get("id") == order_id:
                    return 200, order
            # Check recorded orders
            finals = _final_orders()
            if order_id in finals:
                return 200, finals[order_id]
            return 404, {"code": 40410000, "message": "order not found"}

        return respond

    def _handle_submit(self, request: requests.PreparedRequest) -> tuple[int, Any]:
        import json as json_lib

        body = json_lib.loads(request.body or b"{}")
        coid = body.get("client_order_id")
        if coid in self._submitted_orders:
            return 422, {"code": 40010001, "message": "client_order_id must be unique"}
        # Return the submit payload from buy_whole.json
        submit_payload = _load("buy_whole")["submit"]
        # Update with the submitted order's details
        submit_payload = dict(submit_payload)
        submit_payload["client_order_id"] = coid
        submit_payload["symbol"] = body.get("symbol", "KO")
        submit_payload["side"] = body.get("side", "buy")
        self._order_counter += 1
        submit_payload["id"] = str(uuid.uuid4())
        if body.get("notional") is not None:
            submit_payload["notional"] = body["notional"]
            submit_payload["qty"] = "0"
        else:
            submit_payload["qty"] = str(body.get("qty", "1"))
            submit_payload["notional"] = None
        # Status should be accepted initially (pending_new)
        submit_payload["status"] = "pending_new"
        submit_payload["filled_at"] = None
        submit_payload["filled_avg_price"] = None
        submit_payload["filled_qty"] = "0"
        self._submitted_orders[coid] = submit_payload
        return 200, submit_payload

    def _handle_cancel(self, request: requests.PreparedRequest) -> tuple[int, Any]:
        order_id = urlsplit(request.url or "").path.rsplit("/", 1)[1]
        # Find the order by broker_order_id and mark as cancelled
        for order in self._submitted_orders.values():
            if order.get("id") == order_id:
                order["status"] = "canceled"
                order["canceled_at"] = datetime.now(UTC).isoformat()
                break
        # Return the cancelled order payload for the subsequent get_order call
        cancelled_payload = _load("resting_cancelled")[0]
        cancelled_payload = dict(cancelled_payload)
        cancelled_payload["id"] = order_id
        return 204, None

    def _handle_open_orders(self, request: requests.PreparedRequest) -> tuple[int, Any]:
        # Return open orders based on what we've submitted and not cancelled/filled
        open_orders = [
            order
            for order in self._submitted_orders.values()
            if order.get("status") not in {"filled", "canceled", "expired", "rejected"}
        ]
        return 200, open_orders

    def open_order(self) -> OrderRequest:
        # Use a fresh client_order_id not in recordings
        return OrderRequest(
            client_order_id="test-open-1",
            symbol="KO",
            side=Side.BUY,
            quantity=1,
            position_intent="buy_to_open",
        )

    def filled_order(self) -> OrderRequest:
        # Use a fresh client_order_id not in recordings
        return OrderRequest(
            client_order_id="test-filled-1",
            symbol="KO",
            side=Side.BUY,
            quantity=1,
            position_intent="buy_to_open",
        )

    def two_fills(self) -> tuple[str, str]:
        # The fill_activities fixture has multiple fills; return the first two client_order_ids
        activities = _load("fill_activities")
        finals = _final_orders()
        first_coid = finals[activities[0]["order_id"]]["client_order_id"]
        second_coid = finals[activities[1]["order_id"]]["client_order_id"]
        return (first_coid, second_coid)


def make_harness(kind: str) -> Harness:
    """Factory for test parametrization."""
    if kind == "fake":
        return FakeHarness()
    if kind == "alpaca":
        return AlpacaHarness()
    raise ValueError(f"unknown harness kind: {kind!r}")
