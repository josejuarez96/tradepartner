"""Offline tests for `adapters.alpaca_raw`: no real network access.

`alpaca-py` isn't built on `httpx`, so these monkeypatch the SDK client
methods directly rather than injecting a mock transport -- the point is to
capture exactly what request object reaches the SDK, before any HTTP call
would happen (T2 review round 2, safety-reviewer MUST FIX/tests).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
import requests
from alpaca.common.exceptions import APIError
from alpaca.data.enums import CorporateActionsType, DataFeed
from alpaca.data.historical.corporate_actions import CorporateActionsClient
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.requests import CorporateActionsRequest, StockBarsRequest
from alpaca.trading.client import TradingClient
from requests.adapters import HTTPAdapter

from tradepartner.adapters import alpaca_raw
from tradepartner.config import Settings


def _settings(
    *, api_key: str | None = "PKFAKE1234567890ABCD", api_secret: str | None = "SKFAKE1234567890ABCD"
) -> Settings:
    return Settings(_env_file=None, alpaca_api_key=api_key, alpaca_api_secret=api_secret)


def test_corporate_actions_request_carries_no_total_limit_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`CorporateActionsRequest.limit` defaults to a 1000-item *total* cap across
    every page (verified against the installed alpaca-py source); the raw
    client must pass `limit=None` so a range with more than 1000 actions
    isn't silently truncated."""
    captured: dict[str, CorporateActionsRequest] = {}

    def fake_get_corporate_actions(
        self: CorporateActionsClient, request_params: CorporateActionsRequest
    ) -> dict[str, Any]:
        captured["request"] = request_params
        return {"corporate_actions": {}}

    monkeypatch.setattr(CorporateActionsClient, "get_corporate_actions", fake_get_corporate_actions)

    alpaca_raw.corporate_actions(
        ["SPY"], date(2020, 1, 1), date(2020, 12, 31), settings=_settings()
    )

    assert captured["request"].limit is None
    assert "limit" not in captured["request"].to_request_fields()


def test_alpaca_credentials_error_when_api_key_missing() -> None:
    with pytest.raises(alpaca_raw.AlpacaCredentialsError):
        alpaca_raw.assets_snapshot(["SPY"], settings=_settings(api_key=None))


def test_alpaca_credentials_error_when_api_secret_blank() -> None:
    with pytest.raises(alpaca_raw.AlpacaCredentialsError):
        alpaca_raw.assets_snapshot(["SPY"], settings=_settings(api_secret="   "))


# --- #789: symbol batching (an unbatched 9,500-symbol GET returned HTTP 414) ---


def _batched_settings(per_request: int) -> Settings:
    return Settings(
        _env_file=None,
        alpaca_api_key="PKFAKE1234567890ABCD",
        alpaca_api_secret="SKFAKE1234567890ABCD",
        alpaca={"symbols_per_request": per_request},
    )


def test_symbols_per_request_defaults_to_1000() -> None:
    assert Settings(_env_file=None).alpaca.symbols_per_request == 1000


def test_daily_bars_batches_symbols_and_merges_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[list[str]] = []

    def fake_get_stock_bars(
        self: StockHistoricalDataClient, request_params: StockBarsRequest
    ) -> dict[str, Any]:
        symbols = list(request_params.symbol_or_symbols)
        sent.append(symbols)
        # Two bars per symbol, as the SDK's paging loop would merge them.
        return {s: [{"t": "2026-09-30", "c": 1.0}, {"t": "2026-10-01", "c": 2.0}] for s in symbols}

    monkeypatch.setattr(StockHistoricalDataClient, "get_stock_bars", fake_get_stock_bars)
    symbols = ["A", "B", "C", "D", "E"]

    out = alpaca_raw.daily_bars(
        symbols, date(2026, 9, 30), date(2026, 10, 1), settings=_batched_settings(2)
    )

    assert sent == [["A", "B"], ["C", "D"], ["E"]]
    assert list(out["bars"]) == symbols
    assert sum(len(v) for v in out["bars"].values()) == 10
    assert out["feed"] == "sip"


def test_daily_bars_one_failing_batch_fails_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def fake_get_stock_bars(
        self: StockHistoricalDataClient, request_params: StockBarsRequest
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("HTTP 414 Request-URI Too Large")
        return {s: [{"c": 1.0}] for s in request_params.symbol_or_symbols}

    monkeypatch.setattr(StockHistoricalDataClient, "get_stock_bars", fake_get_stock_bars)

    with pytest.raises(RuntimeError, match="414"):
        alpaca_raw.daily_bars(
            ["A", "B", "C", "D", "E"],
            date(2026, 9, 30),
            date(2026, 9, 30),
            settings=_batched_settings(2),
        )


def test_corporate_actions_batches_symbols_and_merges_per_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[list[str]] = []

    def fake_get_corporate_actions(
        self: CorporateActionsClient, request_params: CorporateActionsRequest
    ) -> dict[str, Any]:
        symbols = list(request_params.symbols or [])
        sent.append(symbols)
        assert request_params.limit is None
        return {
            "cash_dividends": [{"symbol": s} for s in symbols],
            "forward_splits": [{"symbol": s} for s in symbols if s == "C"],
        }

    monkeypatch.setattr(CorporateActionsClient, "get_corporate_actions", fake_get_corporate_actions)

    out = alpaca_raw.corporate_actions(
        ["A", "B", "C"], date(2026, 1, 1), date(2026, 3, 31), settings=_batched_settings(2)
    )

    assert sent == [["A", "B"], ["C"]]
    assert out == {
        "cash_dividends": [{"symbol": "A"}, {"symbol": "B"}, {"symbol": "C"}],
        "forward_splits": [{"symbol": "C"}],
    }


def test_corporate_actions_one_failing_batch_fails_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_get_corporate_actions(
        self: CorporateActionsClient, request_params: CorporateActionsRequest
    ) -> dict[str, Any]:
        if "C" in (request_params.symbols or []):
            raise RuntimeError("HTTP 500")
        return {"cash_dividends": [{"symbol": s} for s in request_params.symbols or []]}

    monkeypatch.setattr(CorporateActionsClient, "get_corporate_actions", fake_get_corporate_actions)

    with pytest.raises(RuntimeError, match="500"):
        alpaca_raw.corporate_actions(
            ["A", "B", "C"], date(2026, 1, 1), date(2026, 3, 31), settings=_batched_settings(2)
        )


def test_daily_bars_sends_a_repeated_symbol_once(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[list[str]] = []

    def fake_get_stock_bars(
        self: StockHistoricalDataClient, request_params: StockBarsRequest
    ) -> dict[str, Any]:
        symbols = list(request_params.symbol_or_symbols)
        sent.append(symbols)
        return {s: [{"c": 1.0}] for s in symbols}

    monkeypatch.setattr(StockHistoricalDataClient, "get_stock_bars", fake_get_stock_bars)

    out = alpaca_raw.daily_bars(
        ["A", "B", "A"], date(2026, 9, 30), date(2026, 9, 30), settings=_batched_settings(2)
    )

    assert sent == [["A", "B"]]
    assert sum(len(v) for v in out["bars"].values()) == 2


# --- #816: an action naming two symbols comes back in both symbols' batches ---

# The live record that stopped the owner's backfill at 2026-03: Alpaca returns
# it to the batch holding `symbol` (GMGI) and to the batch holding `new_symbol`
# (MRDN), byte-identical both times.
_GMGI_REVERSE_SPLIT: dict[str, Any] = {
    "ex_date": "2026-03-03",
    "id": "b1b6b98c-3e47-4a29-b2a3-be259155ddc3",
    "new_cusip": "381098409",
    "new_rate": 1,
    "new_symbol": "MRDN",
    "old_cusip": "381098300",
    "old_rate": 12,
    "payable_date": "2026-03-03",
    "process_date": "2026-03-03",
    "record_date": "2026-03-03",
    "symbol": "GMGI",
}


def _actions_by_batch(
    monkeypatch: pytest.MonkeyPatch, responses: dict[str, dict[str, Any]]
) -> list[list[str]]:
    """Patch the SDK call to answer each batch with `responses[<first symbol>]`."""
    sent: list[list[str]] = []

    def fake_get_corporate_actions(
        self: CorporateActionsClient, request_params: CorporateActionsRequest
    ) -> dict[str, Any]:
        symbols = list(request_params.symbols or [])
        sent.append(symbols)
        return responses[symbols[0]]

    monkeypatch.setattr(CorporateActionsClient, "get_corporate_actions", fake_get_corporate_actions)
    return sent


def test_corporate_actions_drops_an_identical_action_repeated_across_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dividend = {"id": "d-1", "symbol": "AAPL", "rate": 0.26, "ex_date": "2026-03-09"}
    sent = _actions_by_batch(
        monkeypatch,
        {
            "GMGI": {"reverse_splits": [dict(_GMGI_REVERSE_SPLIT)], "cash_dividends": [dividend]},
            "MRDN": {"reverse_splits": [dict(_GMGI_REVERSE_SPLIT)], "cash_dividends": []},
        },
    )

    out = alpaca_raw.corporate_actions(
        ["GMGI", "AAPL", "MRDN"],
        date(2026, 2, 15),
        date(2026, 5, 15),
        settings=_batched_settings(2),
    )

    assert sent == [["GMGI", "AAPL"], ["MRDN"]]
    assert out == {"reverse_splits": [_GMGI_REVERSE_SPLIT], "cash_dividends": [dividend]}


def test_corporate_actions_fails_on_differing_records_with_one_id_across_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revised = {**_GMGI_REVERSE_SPLIT, "old_rate": 10}
    _actions_by_batch(
        monkeypatch,
        {
            "GMGI": {"reverse_splits": [dict(_GMGI_REVERSE_SPLIT)]},
            "MRDN": {"reverse_splits": [revised]},
        },
    )

    with pytest.raises(ValueError, match="b1b6b98c-3e47-4a29-b2a3-be259155ddc3"):
        alpaca_raw.corporate_actions(
            ["GMGI", "MRDN"], date(2026, 2, 15), date(2026, 5, 15), settings=_batched_settings(1)
        )


def test_corporate_actions_keeps_a_repeat_within_one_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only repeats across batches are a batching artefact; a repeat inside one
    # Alpaca response passes through for the parser to refuse.
    _actions_by_batch(
        monkeypatch,
        {"GMGI": {"reverse_splits": [dict(_GMGI_REVERSE_SPLIT), dict(_GMGI_REVERSE_SPLIT)]}},
    )

    out = alpaca_raw.corporate_actions(
        ["GMGI", "MRDN"], date(2026, 2, 15), date(2026, 5, 15), settings=_batched_settings(2)
    )

    assert out == {"reverse_splits": [_GMGI_REVERSE_SPLIT, _GMGI_REVERSE_SPLIT]}


# --- #1314: asof names the company that held a reused ticker that day ---


@pytest.mark.parametrize(("asof", "sent_asof"), [(None, None), (date(2017, 6, 1), "2017-06-01")])
def test_daily_bars_sends_asof_on_every_batch(
    monkeypatch: pytest.MonkeyPatch, asof: date | None, sent_asof: str | None
) -> None:
    sent: list[str | None] = []

    def fake_get_stock_bars(
        self: StockHistoricalDataClient, request_params: StockBarsRequest
    ) -> dict[str, Any]:
        sent.append(request_params.asof)
        return {}

    monkeypatch.setattr(StockHistoricalDataClient, "get_stock_bars", fake_get_stock_bars)
    alpaca_raw.daily_bars(
        ["VAL", "AAPL", "KO"],
        date(2017, 2, 1),
        date(2017, 2, 3),
        asof=asof,
        settings=_batched_settings(2),
    )
    assert sent == [sent_asof, sent_asof]


# --- #1356: the free plan refuses SIP data from the last 15 minutes ---------------


def _sent_utc(instant: datetime | None) -> datetime:
    """`StockBarsRequest` keeps instants as naive UTC; read them back as aware."""
    assert instant is not None
    return instant.replace(tzinfo=UTC) if instant.tzinfo is None else instant


def _capture_bar_requests(monkeypatch: pytest.MonkeyPatch) -> list[StockBarsRequest]:
    sent: list[StockBarsRequest] = []

    def fake_get_stock_bars(
        self: StockHistoricalDataClient, request_params: StockBarsRequest
    ) -> dict[str, Any]:
        sent.append(request_params)
        return {}

    monkeypatch.setattr(StockHistoricalDataClient, "get_stock_bars", fake_get_stock_bars)
    return sent


def test_sip_delay_minutes_defaults_to_15() -> None:
    assert Settings(_env_file=None).alpaca.sip_delay_minutes == 15


def test_daily_bars_caps_a_same_day_sip_end_at_now_minus_the_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 2026-10-08 18:30 ET ingest: the session's 23:59:59 UTC end was in the
    future, inside the free plan's SIP delay, and Alpaca refused the request."""
    sent = _capture_bar_requests(monkeypatch)
    now = datetime(2026, 10, 8, 22, 30, tzinfo=UTC)  # 18:30 ET

    alpaca_raw.daily_bars(
        ["SPY"], date(2026, 10, 1), date(2026, 10, 8), settings=_settings(), clock=lambda: now
    )

    (request,) = sent
    assert _sent_utc(request.end) == now - timedelta(minutes=15)
    assert _sent_utc(request.start) == datetime(2026, 10, 1, tzinfo=UTC)


def test_daily_bars_delay_comes_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _capture_bar_requests(monkeypatch)
    now = datetime(2026, 10, 8, 22, 30, tzinfo=UTC)
    settings = _settings().model_copy(
        update={"alpaca": _settings().alpaca.model_copy(update={"sip_delay_minutes": 40})}
    )

    alpaca_raw.daily_bars(
        ["SPY"], date(2026, 10, 1), date(2026, 10, 8), settings=settings, clock=lambda: now
    )

    assert _sent_utc(sent[0].end) == now - timedelta(minutes=40)


def test_daily_bars_keeps_a_past_end_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """No look-ahead: the cap only ever lowers the end, never past the session's end."""
    sent = _capture_bar_requests(monkeypatch)
    now = datetime(2026, 10, 9, 0, 10, tzinfo=UTC)  # 5 min old cap still after 10-08's end

    alpaca_raw.daily_bars(
        ["SPY"], date(2026, 10, 1), date(2026, 10, 7), settings=_settings(), clock=lambda: now
    )

    assert _sent_utc(sent[0].end) == datetime.combine(date(2026, 10, 7), time.max, tzinfo=UTC)


def test_daily_bars_iex_end_is_not_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _capture_bar_requests(monkeypatch)
    now = datetime(2026, 10, 8, 22, 30, tzinfo=UTC)

    alpaca_raw.daily_bars(
        ["SPY"],
        date(2026, 10, 1),
        date(2026, 10, 8),
        feed=DataFeed.IEX,
        settings=_settings(),
        clock=lambda: now,
    )

    assert _sent_utc(sent[0].end) == datetime.combine(date(2026, 10, 8), time.max, tzinfo=UTC)


def test_daily_bars_skips_the_request_when_the_cap_is_before_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Minutes after midnight UTC, a range of today alone has nothing SIP may serve yet."""
    sent = _capture_bar_requests(monkeypatch)
    now = datetime(2026, 10, 8, 0, 5, tzinfo=UTC)

    out = alpaca_raw.daily_bars(
        ["SPY"], date(2026, 10, 8), date(2026, 10, 8), settings=_settings(), clock=lambda: now
    )

    assert sent == []
    assert out == {"feed": "sip", "bars": {}}


def test_session_bounds_never_end_after_the_last_session() -> None:
    """No look-ahead: for any clock reading the capped end stays inside the range."""
    start, end = date(2026, 10, 1), date(2026, 10, 8)
    session_end = datetime.combine(end, time.max, tzinfo=UTC)
    for hours in range(-48, 72):
        now = session_end + timedelta(hours=hours)
        _, capped = alpaca_raw._session_bounds_utc(
            start, end, not_after=now - timedelta(minutes=15)
        )
        assert capped <= session_end
        assert capped <= now - timedelta(minutes=15)


def test_actions_scan_is_symbol_less_and_uncapped(monkeypatch: pytest.MonkeyPatch) -> None:
    from alpaca.data.enums import CorporateActionsType

    requests: list[CorporateActionsRequest] = []

    def fake_get(
        self: CorporateActionsClient, request_params: CorporateActionsRequest
    ) -> dict[str, Any]:
        requests.append(request_params)
        return {"spin_offs": [], "name_changes": []}

    monkeypatch.setattr(CorporateActionsClient, "get_corporate_actions", fake_get)
    alpaca_raw.corporate_actions_scan(
        [CorporateActionsType.SPIN_OFF, CorporateActionsType.NAME_CHANGE],
        date(2020, 6, 1),
        date(2020, 6, 30),
        settings=_settings(),
    )
    assert len(requests) == 1
    fields = requests[0].to_request_fields()
    assert "symbols" not in fields and "limit" not in fields
    assert requests[0].types == [CorporateActionsType.SPIN_OFF, CorporateActionsType.NAME_CHANGE]


def test_symbol_less_actions_scan_follows_sdk_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages: list[str | None] = []

    def fake_get(self: CorporateActionsClient, path: str, data: dict[str, Any]) -> dict[str, Any]:
        assert path == "/corporate-actions"
        assert "symbols" not in data
        pages.append(data.get("page_token"))
        token = data.get("page_token")
        return {
            "corporate_actions": {"spin_offs": [{"id": "second" if token else "first"}]},
            "next_page_token": None if token else "page-2",
        }

    monkeypatch.setattr(CorporateActionsClient, "get", fake_get)
    result = alpaca_raw.corporate_actions_scan(
        [CorporateActionsType.SPIN_OFF],
        date(2020, 6, 1),
        date(2020, 6, 30),
        settings=_settings(),
    )
    assert pages == [None, "page-2"]
    assert [row["id"] for row in result["spin_offs"]] == ["first", "second"]


# --- #1506 (T171c): the unfiltered assets list for the borrow snapshot ---------


def test_assets_all_sends_one_unfiltered_request_between_two_clock_readings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`get_all_assets()` with no filter (the recorder's request, ADR 0021
    point 3); the raw list comes back unchanged with a reading before the
    request and one after the response."""
    events: list[str] = []
    payload = [{"id": "a-1", "class": "us_equity", "symbol": "AAA", "borrow_status": "x"}]

    def fake_get_all_assets(self: TradingClient, *args: Any, **kwargs: Any) -> Any:
        events.append("request")
        assert (args, kwargs) == ((), {})
        return payload

    readings = iter(
        [datetime(2026, 10, 13, 22, 0, tzinfo=UTC), datetime(2026, 10, 13, 22, 0, 3, tzinfo=UTC)]
    )

    def clock() -> datetime:
        events.append("clock")
        return next(readings)

    monkeypatch.setattr(TradingClient, "get_all_assets", fake_get_all_assets)
    fetched = alpaca_raw.assets_all(_settings(), clock=clock)
    assert events == ["clock", "request", "clock"]
    assert fetched.assets is payload
    assert fetched.fetch_started_utc == datetime(2026, 10, 13, 22, 0, tzinfo=UTC)
    assert fetched.fetch_finished_utc == datetime(2026, 10, 13, 22, 0, 3, tzinfo=UTC)


def test_assets_all_goes_through_the_paper_trading_client_with_the_data_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[TradingClient] = []
    original = alpaca_raw._trading_client

    def spy(settings: Settings) -> TradingClient:
        client = original(settings)
        built.append(client)
        return client

    monkeypatch.setattr(alpaca_raw, "_trading_client", spy)
    monkeypatch.setattr(TradingClient, "get_all_assets", lambda self: [])
    alpaca_raw.assets_all(_settings(), clock=lambda: datetime(2026, 10, 13, tzinfo=UTC))
    (client,) = built
    assert client._use_raw_data is True
    assert "paper-api" in client._base_url


def test_assets_all_checks_credentials_before_any_reading_or_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no request without credentials")

    monkeypatch.setattr(TradingClient, "get_all_assets", never)
    with pytest.raises(alpaca_raw.AlpacaCredentialsError):
        alpaca_raw.assets_all(_settings(api_key=None), clock=never)


def test_assets_all_refuses_a_payload_that_is_not_the_raw_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(TradingClient, "get_all_assets", lambda self: {"assets": []})
    with pytest.raises(TypeError, match="raw assets list"):
        alpaca_raw.assets_all(_settings(), clock=lambda: datetime(2026, 10, 13, tzinfo=UTC))


@pytest.mark.parametrize(
    "factory",
    [
        alpaca_raw._stock_data_client,
        alpaca_raw._corporate_actions_client,
        alpaca_raw._trading_client,
    ],
)
def test_data_clients_get_the_configured_timeout(factory: Any) -> None:
    """#3622: alpaca-py sends no timeout, so each market-data client's session
    gets the adapter that applies `alpaca.data_request_timeout_seconds`."""
    settings = Settings(
        _env_file=None,
        alpaca_api_key="PKFAKE1234567890ABCD",
        alpaca_api_secret="SKFAKE1234567890ABCD",
        alpaca={"data_request_timeout_seconds": 7.5},
    )
    client = factory(settings)
    adapter = client._session.get_adapter("https://data.alpaca.markets/v2/stocks/bars")
    assert isinstance(adapter, alpaca_raw.TimeoutAdapter) and adapter.timeout == 7.5


def test_data_timeout_adapter_keeps_a_caller_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """#3622: the adapter fills in a missing timeout and never overrides a given one."""
    seen: list[Any] = []

    def fake_send(self: HTTPAdapter, request: requests.PreparedRequest, **kwargs: Any) -> str:
        seen.append(kwargs.get("timeout"))
        return "sent"

    monkeypatch.setattr(HTTPAdapter, "send", fake_send)
    adapter = alpaca_raw.TimeoutAdapter(5)
    request = requests.Request("GET", "https://data.alpaca.markets/v2/stocks/bars").prepare()
    adapter.send(request)
    adapter.send(request, timeout=None)
    adapter.send(request, timeout=2.0)
    assert seen == [5, 5, 2.0]


# --- #3542: retry transient errors per batch ---------------------------------------


class _FakeHttpError:
    def __init__(self, status: int) -> None:
        self.response = type("R", (), {"status_code": status})()


def _api_error(status: int) -> APIError:
    return APIError('{"code": 0, "message": "x"}', _FakeHttpError(status))


@pytest.fixture
def _alpaca_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(alpaca_raw, "retry_sleep", sleeps.append)
    return sleeps


def _retry_settings(**alpaca: Any) -> Settings:
    return Settings(
        _env_file=None,
        alpaca_api_key="PKFAKE1234567890ABCD",
        alpaca_api_secret="SKFAKE1234567890ABCD",
        alpaca={"symbols_per_request": 1, **alpaca},
    )


def test_daily_bars_retries_connection_error(
    monkeypatch: pytest.MonkeyPatch, _alpaca_sleeps: list[float]
) -> None:
    calls = 0

    def fake(self: StockHistoricalDataClient, request_params: StockBarsRequest) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise requests.ConnectionError("reset")
        return {s: [{"c": 1.0}] for s in request_params.symbol_or_symbols}

    monkeypatch.setattr(StockHistoricalDataClient, "get_stock_bars", fake)
    out = alpaca_raw.daily_bars(
        ["A"],
        date(2026, 9, 30),
        date(2026, 9, 30),
        settings=_retry_settings(fetch_backoff_seconds=1.5),
    )
    assert out["bars"] == {"A": [{"c": 1.0}]}
    assert calls == 2
    assert _alpaca_sleeps == [1.5]


def test_retry_resends_only_the_failing_batch(
    monkeypatch: pytest.MonkeyPatch, _alpaca_sleeps: list[float]
) -> None:
    per_symbol: dict[str, int] = {}

    def fake(self: StockHistoricalDataClient, request_params: StockBarsRequest) -> dict[str, Any]:
        (symbol,) = request_params.symbol_or_symbols
        per_symbol[symbol] = per_symbol.get(symbol, 0) + 1
        if symbol == "B" and per_symbol[symbol] == 1:
            raise requests.Timeout("slow")
        return {symbol: [{"c": 1.0}]}

    monkeypatch.setattr(StockHistoricalDataClient, "get_stock_bars", fake)
    alpaca_raw.daily_bars(
        ["A", "B", "C"], date(2026, 9, 30), date(2026, 9, 30), settings=_retry_settings()
    )
    assert per_symbol == {"A": 1, "B": 2, "C": 1}


@pytest.mark.parametrize("status", [429, 500, 503])
def test_retry_covers_429_and_5xx_api_errors(
    monkeypatch: pytest.MonkeyPatch, _alpaca_sleeps: list[float], status: int
) -> None:
    calls = 0

    def fake(
        self: CorporateActionsClient, request_params: CorporateActionsRequest
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _api_error(status)
        return {"cash_dividends": []}

    monkeypatch.setattr(CorporateActionsClient, "get_corporate_actions", fake)
    out = alpaca_raw.corporate_actions(
        ["A"], date(2026, 1, 1), date(2026, 3, 31), settings=_retry_settings()
    )
    assert out == {"cash_dividends": []}
    assert calls == 2


def test_scan_retries_a_transient_error(
    monkeypatch: pytest.MonkeyPatch, _alpaca_sleeps: list[float]
) -> None:
    calls = 0

    def fake(
        self: CorporateActionsClient, request_params: CorporateActionsRequest
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise requests.ConnectionError("reset")
        return {"spin_offs": []}

    monkeypatch.setattr(CorporateActionsClient, "get_corporate_actions", fake)
    out = alpaca_raw.corporate_actions_scan(
        [CorporateActionsType.SPIN_OFF],
        date(2020, 6, 1),
        date(2020, 6, 30),
        settings=_retry_settings(),
    )
    assert out == {"spin_offs": []}
    assert calls == 2


def test_a_404_api_error_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, _alpaca_sleeps: list[float]
) -> None:
    calls = 0

    def fake(self: StockHistoricalDataClient, request_params: StockBarsRequest) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise _api_error(404)

    monkeypatch.setattr(StockHistoricalDataClient, "get_stock_bars", fake)
    with pytest.raises(APIError):
        alpaca_raw.daily_bars(
            ["A"], date(2026, 9, 30), date(2026, 9, 30), settings=_retry_settings()
        )
    assert calls == 1
    assert _alpaca_sleeps == []


def test_retries_stop_at_the_configured_attempts_and_reraise_the_last(
    monkeypatch: pytest.MonkeyPatch, _alpaca_sleeps: list[float]
) -> None:
    calls = 0

    def fake(self: StockHistoricalDataClient, request_params: StockBarsRequest) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise requests.ConnectionError(f"reset {calls}")

    monkeypatch.setattr(StockHistoricalDataClient, "get_stock_bars", fake)
    with pytest.raises(requests.ConnectionError, match="reset 3"):
        alpaca_raw.daily_bars(
            ["A"],
            date(2026, 9, 30),
            date(2026, 9, 30),
            settings=_retry_settings(fetch_max_attempts=3, fetch_backoff_seconds=2.0),
        )
    assert calls == 3
    assert _alpaca_sleeps == [2.0, 4.0]
