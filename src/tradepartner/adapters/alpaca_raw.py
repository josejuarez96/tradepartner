"""Thin raw-fetch client over `alpaca-py`.

Wraps `StockHistoricalDataClient`, `CorporateActionsClient` and
`TradingClient`, all constructed with `raw_data=True` so every call returns
the SDK's underlying JSON (plain `dict`/`list`), never an SDK model object
(spec "Interfaces": raw clients return raw payloads; JSON-serializable, so
recordings round-trip through `json.dump`/`json.load` unchanged).

No parsing happens here (spec "Raw payload" definition: "fetch functions
return raw payloads; parsers turn raw payloads into records"). Parsing,
`known_at` stamping and security-master resolution live in
`adapters/alpaca_prices.py` (T12).

Credentials come from `Settings.alpaca_api_key` / `.alpaca_api_secret` via
`.get_secret_value()`; `AlpacaCredentialsError` is raised with a clear
message if either is missing, before any network call.
"""

from __future__ import annotations

import time as _time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from typing import Any

import requests
from alpaca.common.exceptions import APIError
from alpaca.data.enums import Adjustment, CorporateActionsType, DataFeed
from alpaca.data.historical.corporate_actions import CorporateActionsClient
from alpaca.data.historical.news import NewsClient
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.requests import (
    CorporateActionsRequest,
    NewsRequest,
    StockBarsRequest,
    StockLatestTradeRequest,
)
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from pydantic import SecretStr
from requests.adapters import HTTPAdapter

from tradepartner.config import Settings, get_settings

# T3 (#84) confirmed with the owner's keys that the free plan returns SIP
# history for past date ranges (real-time stays IEX-only). The default feed
# now comes from `settings.alpaca.historical_feed`; callers can still pass
# `feed=` explicitly, and every raw-bars payload records the feed actually
# used so a recording or a caller never has to guess.
_FEEDS = {"sip": DataFeed.SIP, "iex": DataFeed.IEX}


def default_feed(settings: Settings | None = None) -> DataFeed:
    """The configured historical feed (`settings.alpaca.historical_feed`)."""
    return _FEEDS[(settings or get_settings()).alpaca.historical_feed]


#: Sleeps between retries; a module name so tests replace it and never wait.
retry_sleep: Callable[[float], None] = _time.sleep


def _is_transient(exc: Exception) -> bool:
    """A connection error, a timeout, or an API error of HTTP 429 or 5xx (#3542)."""
    if isinstance(exc, requests.ConnectionError | requests.Timeout):
        return True
    if isinstance(exc, APIError):
        status = exc.status_code
        return isinstance(status, int) and (status == 429 or status >= 500)
    return False


def _with_retry(
    call: Callable[[], Any],
    settings: Settings,
    *,
    sleep: Callable[[float], None] | None = None,
) -> Any:
    """`call()`, retried on a transient error up to `alpaca.fetch_max_attempts` tries.

    The wait before try `n + 1` is `alpaca.fetch_backoff_seconds * 2**n`. The last
    error is re-raised unchanged, so callers see the same exception types as
    before; any other error (a 4xx) raises at once. Wrap one batch's call, never a
    multi-batch loop, so finished batches are not sent again (#3542).
    """
    wait = sleep or retry_sleep
    attempts = settings.alpaca.fetch_max_attempts
    for attempt in range(attempts):
        try:
            return call()
        except Exception as exc:
            if attempt + 1 >= attempts or not _is_transient(exc):
                raise
            wait(settings.alpaca.fetch_backoff_seconds * 2**attempt)
    raise AssertionError("unreachable")  # pragma: no cover


class AlpacaCredentialsError(RuntimeError):
    """Raised when `ALPACA_API_KEY` / `ALPACA_API_SECRET` are not configured."""


def _non_blank_secret(secret: SecretStr | None) -> str | None:
    """`secret`'s value, or `None` if it's unset or blank/whitespace-only.

    A `.env` line like `ALPACA_API_KEY=` sets the value to `""`, which is
    "configured" as far as `SecretStr | None` is concerned but not usable;
    treat it the same as missing (T2 review round 2, safety-reviewer).
    """
    if secret is None:
        return None
    value = secret.get_secret_value()
    return value if value.strip() else None


def _credentials(settings: Settings) -> tuple[str, str]:
    api_key = _non_blank_secret(settings.alpaca_api_key)
    api_secret = _non_blank_secret(settings.alpaca_api_secret)
    if api_key is None or api_secret is None:
        raise AlpacaCredentialsError(
            "ALPACA_API_KEY and ALPACA_API_SECRET must be set (see .env.example) "
            "before fetching Alpaca data."
        )
    return api_key, api_secret


#: The Alpaca statuses worth asking again: rate limit and the transient server
#: errors. One definition for the order client's retry and the data adapter's
#: transient test (#3631); it lives here so no data module imports the order client.
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class TimeoutAdapter(HTTPAdapter):
    """An `HTTPAdapter` that applies `timeout` to every request sent without one;
    the SDK's session passes none, so without this a request could hang forever."""

    def __init__(self, timeout: float) -> None:
        super().__init__()
        self.timeout = timeout

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        """Send with the configured timeout unless the caller set one."""
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self.timeout
        return super().send(request, **kwargs)


def _with_timeout[
    ClientT: (StockHistoricalDataClient, CorporateActionsClient, NewsClient, TradingClient)
](client: ClientT, settings: Settings) -> ClientT:
    """`client` with `alpaca.data_request_timeout_seconds` on every HTTPS request (#3622).

    `_session` is a private SDK attribute, pinned by a test so an upgrade that
    renames it fails loudly. The SDK's own retry (`_retry`) is left as it is.
    """
    client._session.mount("https://", TimeoutAdapter(settings.alpaca.data_request_timeout_seconds))
    return client


def _stock_data_client(settings: Settings) -> StockHistoricalDataClient:
    api_key, secret_key = _credentials(settings)
    return _with_timeout(
        StockHistoricalDataClient(api_key=api_key, secret_key=secret_key, raw_data=True), settings
    )


def _corporate_actions_client(settings: Settings) -> CorporateActionsClient:
    api_key, secret_key = _credentials(settings)
    return _with_timeout(
        CorporateActionsClient(api_key=api_key, secret_key=secret_key, raw_data=True), settings
    )


def _trading_client(settings: Settings) -> TradingClient:
    api_key, secret_key = _credentials(settings)
    # `paper=True` selects the paper-trading base URL for the *trading*
    # endpoints; the assets snapshot is account-agnostic reference data, so
    # this has no bearing on which market data is returned.
    return _with_timeout(
        TradingClient(api_key=api_key, secret_key=secret_key, raw_data=True, paper=True), settings
    )


def _symbol_batches(symbols: list[str], settings: Settings) -> list[list[str]]:
    """`symbols` in order, in batches of at most `alpaca.symbols_per_request` (#789).

    alpaca-py sends the whole list comma-joined in one GET, which Alpaca refuses
    with HTTP 414 once the URL grows too long. Repeats are dropped (first one
    kept) so a symbol split across two batches cannot return its bars twice. An
    empty list stays one request, unchanged from the unbatched behaviour.
    """
    unique = list(dict.fromkeys(symbols))
    size = settings.alpaca.symbols_per_request
    return [unique[i : i + size] for i in range(0, len(unique), size)] or [unique]


def _merge_batches(payloads: list[Any]) -> dict[str, Any]:
    """Merge per-batch raw payloads key by key, list values concatenated in batch order.

    The same rule alpaca-py's own paging loop applies across pages; any exception
    from a batch has already propagated, so a partial merge is never returned.
    """
    merged: dict[str, Any] = {}
    for payload in payloads:
        if not isinstance(payload, dict):  # raw_data=True always returns a dict
            raise TypeError(f"expected a raw dict payload, got {type(payload).__name__}")
        for key, value in payload.items():
            if isinstance(value, list):
                merged.setdefault(key, []).extend(value)
            else:
                merged[key] = value
    return merged


def _drop_actions_seen_in_earlier_batches(payloads: list[Any]) -> list[Any]:
    """`payloads` without the action rows an earlier batch already returned (#816).

    Alpaca returns an action that names two symbols (e.g. a reverse split with
    a `new_symbol`) to the batch holding either symbol, so the same `id` can
    come back once per batch. A row is dropped only when an earlier batch held
    a row of the same category and `id` that is identical in every field; a
    differing row with that `id` raises `ValueError` (fail closed). Rows
    without an `id`, and repeats inside one response, are left alone for the
    parser to judge.
    """
    seen: dict[tuple[str, str], Any] = {}
    kept: list[Any] = []
    for payload in payloads:
        if not isinstance(payload, dict):  # raw_data=True always returns a dict
            raise TypeError(f"expected a raw dict payload, got {type(payload).__name__}")
        batch_seen: dict[tuple[str, str], Any] = {}
        filtered: dict[str, Any] = {}
        for category, rows in payload.items():
            if not isinstance(rows, list):
                filtered[category] = rows
                continue
            filtered[category] = []
            for row in rows:
                action_id = row.get("id") if isinstance(row, dict) else None
                if action_id is None:
                    filtered[category].append(row)
                    continue
                key = (category, action_id)
                if key in seen:
                    if row != seen[key]:
                        raise ValueError(
                            f"batches disagree on the {category} action {action_id!r}: "
                            f"{seen[key]!r} != {row!r}"
                        )
                    continue
                batch_seen.setdefault(key, row)
                filtered[category].append(row)
        seen.update(batch_seen)
        kept.append(filtered)
    return kept


def _session_bounds_utc(
    start: date, end: date, *, not_after: datetime | None = None
) -> tuple[datetime, datetime]:
    """`[start, end]` session dates as an inclusive tz-aware UTC instant range.

    `alpaca-py` requests take instants, not dates; callers of this module
    pass session dates, matching `calendar.py`'s convention (a session is a
    `date`, an instant is a tz-aware UTC `datetime`).

    `not_after` (#1356) caps the end: the range ends at the earlier of the
    last session's `23:59:59.999999 UTC` and `not_after`, so the cap can only
    shorten the range, never extend it past the last session.
    """
    end_utc = datetime.combine(end, time.max, tzinfo=UTC)
    if not_after is not None:
        end_utc = min(end_utc, not_after)
    return datetime.combine(start, time.min, tzinfo=UTC), end_utc


def daily_bars(
    symbols: list[str],
    start: date,
    end: date,
    *,
    feed: DataFeed | None = None,
    asof: date | None = None,
    settings: Settings | None = None,
    clock: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Raw, unadjusted daily bars for `symbols` over `[start, end]`.

    Returns `{"feed": <feed used>, "bars": <raw payload>}` so the feed that
    produced the bars travels with them (spec: "expose the feed used").
    `feed=None` means the configured `alpaca.historical_feed`. Always
    `adjustment=raw` per ADR 0003 rule 1 (adjustment happens at read time
    in the store, never at the source). Symbols go out in batches of at most
    `alpaca.symbols_per_request` (#789), each paged by the SDK, merged in order;
    a batch is retried on a transient error (#3542), then a failing batch fails the whole call.

    `asof` (#1314) is Alpaca's symbol-mapping day: each symbol names the
    company that traded under it that day, not today's holder (a reused
    ticker). `None` sends no `asof`, so Alpaca maps to today's holder.

    On the SIP feed the request's end is capped at `clock()` minus
    `alpaca.sip_delay_minutes` (#1356): the free plan refuses SIP data from
    the last 15 minutes, and a range ending today otherwise ends at
    23:59:59 UTC, in the future. If the cap falls before the range's start,
    nothing is servable yet: no request is sent and the bars are empty.
    `clock` defaults to the wall clock, read once.
    """
    settings = settings or get_settings()
    feed = feed or default_feed(settings)
    not_after = None
    if feed == DataFeed.SIP:
        now = (clock or (lambda: datetime.now(UTC)))()
        if now.tzinfo is None:
            raise ValueError("clock() returned a naive datetime; it must be tz-aware UTC")
        not_after = now.astimezone(UTC) - timedelta(minutes=settings.alpaca.sip_delay_minutes)
    start_utc, end_utc = _session_bounds_utc(start, end, not_after=not_after)
    if end_utc < start_utc:
        return {"feed": feed.value, "bars": {}}
    client = _stock_data_client(settings)

    def fetch(batch: list[str]) -> Any:
        return client.get_stock_bars(
            StockBarsRequest(
                symbol_or_symbols=batch,
                start=start_utc,
                end=end_utc,
                timeframe=TimeFrame.Day,
                adjustment=Adjustment.RAW,
                feed=feed,
                asof=None if asof is None else asof.isoformat(),
            )
        )

    raw_bars = _merge_batches(
        [
            _with_retry(partial(fetch, batch), settings)
            for batch in _symbol_batches(symbols, settings)
        ]
    )
    return {"feed": feed.value, "bars": raw_bars}


def corporate_actions(
    symbols: list[str],
    start: date,
    end: date,
    *,
    settings: Settings | None = None,
    types: Sequence[CorporateActionsType] | None = None,
) -> Any:
    """Raw corporate-actions payload (splits, dividends, ...) for `symbols`,
    of every type, or only `types` when given (#3058: the spin-off backfill
    asks for `spin_off` alone).

    `CorporateActionsRequest.limit` defaults to `1000` **as a total cap
    across every page**, not a per-page size: `alpaca-py`'s `_get_marketdata`
    paging loop shrinks its per-request `limit` as pages accumulate and
    stops once `1000` results have been returned in total, silently
    truncating any range with more corporate actions than that (verified
    against the installed `alpaca-py` 0.44.0 `RESTClient._get_marketdata`
    source; T2 review round 2, safety-reviewer MUST FIX). Passing
    `limit=None` here removes the request's `limit` field entirely
    (`CorporateActionsRequest.to_request_fields()` omits `None` fields), so
    paging is governed only by `get_corporate_actions`'s own fixed
    `page_size=1000`/`page_limit=1000` per-page arguments and continues
    until the API stops returning a `next_page_token` — i.e. it always
    fetches everything. Symbols go out in batches of at most
    `alpaca.symbols_per_request` (#789), each paged to completion, and the
    per-type lists are concatenated in batch order; any failing batch fails
    the whole call. An action an earlier batch already returned identically is
    dropped, and one returned differently fails the call (#816).
    """
    settings = settings or get_settings()
    client = _corporate_actions_client(settings)

    def fetch(batch: list[str]) -> Any:
        return client.get_corporate_actions(
            CorporateActionsRequest(
                symbols=batch,
                types=None if types is None else list(types),
                start=start,
                end=end,
                limit=None,
            )
        )

    return _merge_batches(
        _drop_actions_seen_in_earlier_batches(
            [
                _with_retry(partial(fetch, batch), settings)
                for batch in _symbol_batches(symbols, settings)
            ]
        )
    )


def corporate_actions_scan(
    types: Sequence[CorporateActionsType],
    start: date,
    end: date,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Fully paged, symbol-less corporate-action scan over process dates."""
    settings = settings or get_settings()
    client = _corporate_actions_client(settings)
    payload = _with_retry(
        lambda: client.get_corporate_actions(
            CorporateActionsRequest(types=list(types), start=start, end=end, limit=None)
        ),
        settings,
    )
    if not isinstance(payload, dict):
        raise TypeError(f"expected a raw dict payload, got {type(payload).__name__}")
    return payload


def assets_snapshot(
    symbols: list[str],
    *,
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """Raw assets-endpoint snapshot for `symbols` (current-only; one call per symbol).

    `TradingClient.get_all_assets` has no per-symbol filter (only status,
    class, exchange, attributes), so the assets snapshot is fetched one
    symbol at a time via `GET /v2/assets/{symbol}`.
    """
    settings = settings or get_settings()
    client = _trading_client(settings)
    snapshot: list[dict[str, Any]] = []
    for symbol in symbols:
        raw_asset = client.get_asset(symbol)
        snapshot.append(dict(raw_asset))
    return snapshot


#: What the kept and recorded assets files name as their request (the
#: recorder's `endpoint` field; `ingest --import-dir` checks it ends with
#: `ASSETS_REQUEST`): the trading client is built `paper=True`.
ASSETS_ENDPOINT = "paper GET /v2/assets"
ASSETS_REQUEST = "GET /v2/assets"


@dataclass(frozen=True)
class AssetsFetch:
    """One unfiltered `GET /v2/assets` response and the two clock readings
    around it (data-foundation spec, amendment 2026-10-11 #1506, "source,
    ingest and import"; ADR 0021 point 2). `assets` is the raw JSON list as
    the API sent it (`id`, `class`, `borrow_status` under those names);
    `fetch_finished_utc`, read after the response arrived, is the only
    `known_at` the ingest may stamp. The readings are kept as the clock gave
    them: the ingest, not this client, refuses a naive or reversed pair."""

    assets: list[dict[str, Any]]
    fetch_started_utc: datetime
    fetch_finished_utc: datetime


def assets_all(
    settings: Settings | None = None,
    *,
    clock: Callable[[], datetime] | None = None,
) -> AssetsFetch:
    """Every asset Alpaca lists, from one `TradingClient.get_all_assets()`
    with **no** filter (no status, class, exchange or attribute), exactly the
    request the scratch recorder makes, so a snapshot is never a differently
    filtered list (ADR 0021 point 3). Through `_trading_client`: the data key
    pair, `paper=True` (spec open question 21), `raw_data=True`.

    `clock` (default the wall clock) is read once just before the request
    and once after the response, and both readings are returned with the
    raw list; credentials are checked before either reading, so a missing
    key makes no request and reads no clock.
    """
    settings = settings or get_settings()
    client = _trading_client(settings)
    now = clock or (lambda: datetime.now(UTC))
    started = now()
    raw: Any = client.get_all_assets()
    finished = now()
    if not isinstance(raw, list):  # raw_data=True returns the JSON list
        raise TypeError(f"expected the raw assets list, got {type(raw).__name__}")
    return AssetsFetch(
        assets=raw,
        fetch_started_utc=started,
        fetch_finished_utc=finished,
    )


def news(
    symbol: str,
    start: datetime | None,
    limit: int,
    *,
    settings: Settings | None = None,
) -> Any:
    """Raw Alpaca news items for one `symbol`, newest first, at most `limit`.

    Read-only research input (`research_tools`); one page, never followed.
    `include_content` is off: headline, summary, source, time and URL only.
    """
    settings = settings or get_settings()
    api_key, secret_key = _credentials(settings)
    client = _with_timeout(
        NewsClient(api_key=api_key, secret_key=secret_key, raw_data=True), settings
    )
    return client.get_news(
        NewsRequest(
            symbols=symbol,
            start=start,
            limit=limit,
            sort="desc",
            include_content=False,
        )
    )


def latest_trade(symbol: str, *, settings: Settings | None = None) -> Any:
    """Raw latest trade for one `symbol` on the free IEX feed (read-only research)."""
    settings = settings or get_settings()
    client = _stock_data_client(settings)
    return client.get_stock_latest_trade(
        StockLatestTradeRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX)
    )
