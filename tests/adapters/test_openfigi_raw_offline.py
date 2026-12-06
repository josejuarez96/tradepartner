"""No live API calls: verify mapping batches, pace, key handling and clocks."""

import json
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
from pydantic import SecretStr

from tradepartner.adapters import openfigi_raw
from tradepartner.adapters.openfigi_raw import OpenfigiPartialError, map_tickers
from tradepartner.config import OpenfigiConfig


def test_keyless_batches_and_paces(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    elapsed = [0.0]
    sizes = []
    sent_times = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "X-OPENFIGI-APIKEY" not in request.headers
        assert all(job["idType"] == "TICKER" and job["exchCode"] == "US" for job in body)
        sizes.append(len(body))
        sent_times.append(elapsed[0])
        return httpx.Response(200, json=[{"warning": "No identifier found."} for _ in body])

    def tick() -> datetime:
        value = datetime(2026, 10, 16, tzinfo=UTC) + timedelta(seconds=elapsed[0])
        elapsed[0] += 0.001
        return value

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = map_tickers(
            [f"T{i}" for i in range(126)],
            OpenfigiConfig(enabled=True),
            client=client,
            clock=tick,
            monotonic=lambda: elapsed[0],
            sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
        )
    assert max(sizes) == 5
    assert len(sizes) == 26
    assert sent_times[25] - sent_times[0] >= 60
    assert all(sent < received for _, sent, received in result)


def test_keyed_limits_and_secret_free_error(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "synthetic-short-key"
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    assert OpenfigiConfig().limits(keyed=True) == (25, 6, 100)
    assert OpenfigiConfig().limits(keyed=False) == (25, 60, 5)

    def fail(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-OPENFIGI-APIKEY"] == secret
        assert len(json.loads(request.content)) == 100
        raise httpx.ConnectError(f"transport leaked {secret}")

    with (
        httpx.Client(transport=httpx.MockTransport(fail)) as client,
        pytest.raises(RuntimeError) as caught,
    ):
        map_tickers(
            [f"T{i}" for i in range(100)],
            OpenfigiConfig(enabled=True),
            api_key=SecretStr(f"  {secret} "),
            client=client,
            sleep=lambda _seconds: None,
        )
    assert secret not in str(caught.value)


def test_keyed_request_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    now = [0.0]
    starts = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert len(body) <= 100
        starts.append(now[0])
        return httpx.Response(200, json=[{} for _ in body])

    def tick() -> datetime:
        value = datetime(2026, 10, 16, tzinfo=UTC) + timedelta(seconds=now[0])
        now[0] += 0.001
        return value

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        map_tickers(
            [f"T{i}" for i in range(2501)],
            OpenfigiConfig(enabled=True),
            api_key=SecretStr("synthetic-key"),
            client=client,
            clock=tick,
            monotonic=lambda: now[0],
            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
        )
    assert len(starts) == 26
    assert starts[25] - starts[0] >= 6


def test_disabled_client_refuses_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="disabled"):
        map_tickers(["VZ"], OpenfigiConfig())


def test_429_retries_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    calls = []
    slept = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429 if len(calls) == 1 else 200, json=[{}])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = map_tickers(
            ["VZ"], OpenfigiConfig(enabled=True), client=client, sleep=slept.append
        )
    assert len(result) == 1 and len(calls) == 2
    assert slept == [60]


@pytest.mark.parametrize(
    "bad",
    [
        datetime(2026, 10, 16),  # noqa: DTZ001 - deliberately naive
        datetime(2026, 10, 16, tzinfo=timezone(timedelta(hours=-4))),
    ],
)
def test_clock_must_be_utc_aware(bad: datetime) -> None:
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _: pytest.fail("request sent"))
        ) as client,
        pytest.raises(ValueError, match="UTC-aware"),
    ):
        map_tickers(["VZ"], OpenfigiConfig(enabled=True), client=client, clock=lambda: bad)


def test_the_key_comes_only_from_the_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    """#3153: the key is `Settings.openfigi_api_key`, passed in; the process
    environment alone is not read (Settings reads it, and `.env`, for the caller)."""
    monkeypatch.setenv("OPENFIGI_API_KEY", "env-only-key")

    def respond(request: httpx.Request) -> httpx.Response:
        assert "X-OPENFIGI-APIKEY" not in request.headers
        return httpx.Response(200, json=[{}])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        map_tickers(["VZ"], OpenfigiConfig(enabled=True), client=client)
        map_tickers(["VZ"], OpenfigiConfig(enabled=True), api_key=SecretStr("  "), client=client)


def test_owned_client_ignores_environment_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """#3999: a proxy in the process environment cannot reroute keyed requests."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    seen: list[dict[str, object]] = []
    real = httpx.Client
    stub = httpx.MockTransport(lambda _: httpx.Response(200, json=[{}]))

    def build(**kwargs: object) -> httpx.Client:
        seen.append(kwargs)
        return real(**kwargs, transport=stub)  # type: ignore[arg-type]

    monkeypatch.setattr(openfigi_raw.httpx, "Client", build)
    map_tickers(["VZ"], OpenfigiConfig(enabled=True), api_key=SecretStr("synthetic-key"))
    assert len(seen) == 1
    assert seen[0].get("trust_env") is False


def _run(
    statuses: list[object], config: OpenfigiConfig | None = None, tickers: int = 1
) -> tuple[list[object], list[float], list[tuple[list[object], datetime, datetime]]]:
    """Feed `statuses` to successive posts (an Exception is raised); return the
    statuses seen, the sleeps and the batches."""
    seen: list[object] = []
    slept: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        item = statuses[len(seen)]
        seen.append(item)
        if isinstance(item, Exception):
            raise item
        assert isinstance(item, int)
        body = json.loads(request.content)
        return httpx.Response(item, json=[{} for _ in body] if item == 200 else {})

    tick = [0.0]

    def clock() -> datetime:
        tick[0] += 0.001
        return datetime(2026, 10, 16, tzinfo=UTC) + timedelta(seconds=tick[0])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = map_tickers(
            [f"T{i}" for i in range(tickers)],
            config or OpenfigiConfig(enabled=True),
            client=client,
            clock=clock,
            monotonic=lambda: tick[0],
            sleep=slept.append,
        )
    return seen, slept, result


def test_transport_error_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    seen, slept, result = _run([httpx.ConnectError("dropped"), 200])
    assert len(seen) == 2 and len(result) == 1
    assert slept == [5.0]


def test_5xx_is_retried_with_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    config = OpenfigiConfig(enabled=True, backoff_seconds=2.0)
    seen, slept, result = _run([503, 502, 200], config)
    assert len(seen) == 3 and len(result) == 1
    assert slept == [2.0, 4.0]


def test_4xx_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    with pytest.raises(OpenfigiPartialError):
        _run([400, 200])


def test_two_429s_then_200_succeed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    seen, slept, result = _run([429, 429, 200])
    assert len(seen) == 3 and len(result) == 1
    assert slept == [60, 60]


def test_attempts_are_bounded_by_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    config = OpenfigiConfig(enabled=True, max_attempts=2)
    with pytest.raises(OpenfigiPartialError):
        _run([503, 503, 200], config)


def test_failure_on_batch_3_keeps_batches_1_and_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    secret = "synthetic-short-key"
    codes = [200, 200, 500, 500, 500]
    seen: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        code = codes[len(seen)]
        seen.append(code)
        return httpx.Response(code, json=[{} for _ in json.loads(request.content)])

    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        pytest.raises(OpenfigiPartialError) as caught,
    ):
        map_tickers(
            [f"T{i}" for i in range(400)],
            OpenfigiConfig(enabled=True),
            api_key=SecretStr(secret),
            client=client,
            sleep=lambda _seconds: None,
        )
    assert len(caught.value.completed) == 2
    assert all(len(batch) == 100 for batch, _, _ in caught.value.completed)
    assert secret not in str(caught.value) and "openfigi.com" not in str(caught.value)
