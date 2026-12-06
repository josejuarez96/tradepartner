"""Batched, paced OpenFIGI V3 mapping; errors never include the API key."""

from __future__ import annotations

import json
import time
from collections import deque
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from tradepartner.cli_record import SCRUBBED, scrub_json
from tradepartner.config import OpenfigiConfig

_ENDPOINT = "https://api.openfigi.com/v3/mapping"


def _utc_clock(clock: Callable[[], datetime]) -> datetime:
    value = clock()
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError("OpenFIGI clock must be UTC-aware")
    return value


def _api_key(api_key: SecretStr | None) -> str:
    """The key sent on the wire: `Settings.openfigi_api_key`, stripped, or "" (#3153)."""
    return "" if api_key is None else api_key.get_secret_value().strip()


class OpenfigiPartialError(RuntimeError):
    """A batch failed after its retries; `completed` holds the batches finished before
    it, in request order. The message carries no key and no URL."""

    def __init__(self, completed: list[tuple[list[Any], datetime, datetime]]) -> None:
        super().__init__("OpenFIGI mapping request failed")
        self.completed = list(completed)


def map_tickers(
    tickers: Sequence[str],
    config: OpenfigiConfig,
    *,
    api_key: SecretStr | None = None,
    client: httpx.Client | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[tuple[list[Any], datetime, datetime]]:
    """Return (response, sent, received) for each batch in request order. `api_key` is
    `Settings.openfigi_api_key` (shell or `.env`); without one the keyless limits apply.

    Transport errors, 5xx and 429 retry up to `config.max_attempts` per batch (a 429
    waits the window, the others `backoff_seconds * 2**attempt`); other failures stop
    at once. A failed batch raises `OpenfigiPartialError` holding the finished ones."""
    if not config.enabled:
        raise ValueError("OpenFIGI client is disabled")
    key = _api_key(api_key)
    requests, window, jobs = config.limits(keyed=bool(key))
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-OPENFIGI-APIKEY"] = key
    owned = client is None
    client = client or httpx.Client(timeout=30, trust_env=False)
    recent: deque[float] = deque()
    batches: list[tuple[list[Any], datetime, datetime]] = []
    try:
        for offset in range(0, len(tickers), jobs):
            body = [
                {"idType": "TICKER", "idValue": ticker, "exchCode": "US"}
                for ticker in tickers[offset : offset + jobs]
            ]
            for attempt in range(config.max_attempts):
                now = monotonic()
                while recent and now - recent[0] >= window:
                    recent.popleft()
                if len(recent) >= requests:
                    sleep(max(0, window - (now - recent[0])))
                    now = monotonic()
                    while recent and now - recent[0] >= window:
                        recent.popleft()
                recent.append(now)
                sent = _utc_clock(clock)
                last = attempt + 1 >= config.max_attempts
                try:
                    response = client.post(_ENDPOINT, json=body, headers=headers)
                    if response.status_code == 429 and not last:
                        sleep(window)
                        continue
                    if response.status_code >= 500 and not last:
                        sleep(config.backoff_seconds * 2**attempt)
                        continue
                    response.raise_for_status()
                    payload = response.json()
                except httpx.TransportError:
                    if not last:
                        sleep(config.backoff_seconds * 2**attempt)
                        continue
                    raise OpenfigiPartialError(batches) from None
                except (httpx.HTTPError, ValueError):
                    raise OpenfigiPartialError(batches) from None
                received = _utc_clock(clock)
                if received <= sent:
                    raise ValueError("OpenFIGI response clock must follow request clock")
                break
            if not isinstance(payload, list) or len(payload) != len(body):
                raise ValueError("OpenFIGI mapping response has wrong length")
            batches.append((payload, sent, received))
    finally:
        if owned:
            client.close()
    return batches


def record_mapping_fixture(
    path: Path,
    tickers: Sequence[str],
    responses: list[Any],
    *,
    api_key: SecretStr | None = None,
) -> None:
    """Write a scrubbed mapping fixture; never serialize the key (`api_key`, as
    `map_tickers` takes it)."""
    raw_key = "" if api_key is None else api_key.get_secret_value()
    key = _api_key(api_key)
    document = {
        "tickers": list(tickers),
        "responses": responses,
        "headers": {"X-OPENFIGI-APIKEY": SCRUBBED} if key else {},
    }
    clean, _ = scrub_json(document, secrets=[value for value in (raw_key, key) if value])
    path.write_text(json.dumps(clean, indent=2) + "\n")
