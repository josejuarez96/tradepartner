"""#3931: the stamp path's raw fetches (a CIK's submissions payload and its
first SGML anchor header) run on `edgar.stamp_fetch_workers` threads, and the
main thread takes every answer in order, so the stamps, the cache files, the
counts, #3825's item failures and outage streak, and the request set are the
one-at-a-time path's.

These drive `EdgarFilingSource._stamp` over a fake transport that serves
Range reads as SEC does (a 4,096-byte header read is cut there) and fails the
test on any unrouted URL. No SEC request is made.
"""

from __future__ import annotations

import itertools
import json
import threading
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import httpx
import pytest
from edgar_transport import EdgarRouter, edgar_settings

from tradepartner.adapters import edgar_raw, edgar_source
from tradepartner.adapters.edgar import UnstampedFiling
from tradepartner.adapters.edgar_source import EdgarFilingSource, ItemOutageError
from tradepartner.config import Settings

CLOCK = datetime(2024, 6, 1, 12, tzinfo=UTC)
_ET = ZoneInfo("America/New_York")
Kept = dict[str, dict[str, tuple[UnstampedFiling, tuple[int, int]]]]


def _cik(n: int) -> str:
    return f"{1_900_000 + n:010d}"


def _acc(n: int, k: int = 0) -> str:
    return f"{1_900_000 + n:010d}-24-{k:06d}"


def _api(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _header(accession: str, at: datetime | None, pad: int = 0) -> str:
    stamp = f"<ACCEPTANCE-DATETIME>{at.astimezone(_ET):%Y%m%d%H%M%S}\n" if at else ""
    return (
        f"<SEC-DOCUMENT>{accession}.txt : 20240305\n<SEC-HEADER>{accession}.hdr.sgml : 20240305\n"
        f"{stamp}ACCESSION NUMBER:\t\t{accession}\nCONFORMED SUBMISSION TYPE:\t4\n"
        + "FILER:\t\tpadding\n" * pad
        + "</SEC-HEADER>\n<DOCUMENT>\n"
    )


def _ranged(body: str) -> Callable[[httpx.Request], httpx.Response]:
    """SEC's answer to a `Range: bytes=0-N` read: the first N+1 bytes."""
    data = body.encode()

    def handler(request: httpx.Request) -> httpx.Response:
        wanted = request.headers.get("Range", "")
        if wanted.startswith("bytes=0-"):
            return httpx.Response(206, content=data[: int(wanted.removeprefix("bytes=0-")) + 1])
        return httpx.Response(200, content=data)

    return handler


def _header_url(cik: str, accession: str) -> str:
    return (
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
        f"{accession.replace('-', '')}/{accession}.txt"
    )


def _sub_url(cik: str) -> str:
    return f"https://data.sec.gov/submissions/CIK{cik}.json"


def _recent(rows: list[tuple[str, datetime, date]]) -> dict[str, Any]:
    return {
        "accessionNumber": [a for a, _, _ in rows],
        "form": ["4"] * len(rows),
        "primaryDocument": ["doc.xml"] * len(rows),
        "isInlineXBRL": [0] * len(rows),
        "acceptanceDateTime": [_api(at) for _, at, _ in rows],
        "filingDate": [d.isoformat() for _, _, d in rows],
    }


def _at(n: int) -> datetime:
    return datetime(2024, 3, 5, 21, 0, tzinfo=UTC) + timedelta(minutes=n)


class Fixture:
    """CIKs covering each stamp outcome; `kept` lists them in a fixed order."""

    def __init__(self, router: EdgarRouter) -> None:
        self.router = router
        self.kept: Kept = {}

    def want(self, cik: str, accession: str, filed: date = date(2024, 3, 5)) -> None:
        quarter = (filed.year, (filed.month - 1) // 3 + 1)
        row = UnstampedFiling(cik, f"Name {cik}", "4", accession, filed)
        self.kept.setdefault(cik, {})[accession] = (row, quarter)

    def plain(self, n: int, accessions: int = 1, shift: timedelta = timedelta()) -> None:
        cik = _cik(n)
        rows = [(_acc(n, k), _at(n * 10 + k), date(2024, 3, 5)) for k in range(accessions)]
        payload = {
            "cik": cik,
            "filings": {"recent": _recent([(a, at + shift, d) for a, at, d in rows])},
        }
        self.router.add(_sub_url(cik), payload)
        for accession, at, _ in rows:
            self.router.add(_header_url(cik, accession), _ranged(_header(accession, at)))
            self.want(cik, accession)


def _fixture(router: EdgarRouter, count: int = 6) -> Fixture:
    f = Fixture(router)
    f.plain(1)
    f.plain(2, accessions=2, shift=timedelta(hours=4))  # payload late: every header read
    cik = _cik(3)  # 404: one CIK's item failure (#3822), fenced
    router.add(_sub_url(cik), 404)
    f.want(cik, _acc(3))
    cik = _cik(4)  # SEC's empty answer: nothing stamped, nothing unstampable
    router.add(_sub_url(cik), {})
    f.want(cik, _acc(4))
    cik = _cik(5)  # a long header: the 4,096-byte read is cut, the 65,536 one asked
    router.add(
        _sub_url(cik),
        {"cik": cik, "filings": {"recent": _recent([(_acc(5), _at(50), date(2024, 3, 5))])}},
    )
    router.add(_header_url(cik, _acc(5)), _ranged(_header(_acc(5), _at(50), pad=400)))
    f.want(cik, _acc(5))
    cik = _cik(6)  # one listed, one absent from a settled quarter (unstampable), one paged
    page = f"CIK{cik}-submissions-001.json"
    router.add(
        _sub_url(cik),
        {
            "cik": cik,
            "filings": {
                "recent": _recent([(_acc(6), _at(60), date(2024, 3, 5))]),
                "files": [{"name": page}],
            },
        },
    )
    router.add(
        f"https://data.sec.gov/submissions/{page}",
        _recent([(_acc(6, 1), _at(61) - timedelta(days=400), date(2023, 1, 30))]),
    )
    for k, at in ((0, _at(60)), (1, _at(61) - timedelta(days=400))):
        router.add(_header_url(cik, _acc(6, k)), _ranged(_header(_acc(6, k), at)))
    f.want(cik, _acc(6))
    f.want(cik, _acc(6, 1), filed=date(2023, 1, 30))
    f.want(cik, _acc(6, 2), filed=date(2023, 10, 2))
    # A shared accession, unstamped under both: the first fetches, the second reuses (#3911).
    f.plain(7)
    f.want(_cik(8), _acc(7))
    for n in range(9, 9 + count):
        f.plain(n)
    # Bodies that are not a payload: JSON null (an item failure) and not JSON at all.
    for n, body in ((40, "null"), (41, "not json{")):
        router.add(_sub_url(_cik(n)), lambda _r, b=body: httpx.Response(200, content=b.encode()))
        f.want(_cik(n), _acc(n))
    # The anchor header itself fails: gone, a 5xx past the retries, no acceptance.
    headers: tuple[tuple[int, Any], ...] = (
        (42, 404),
        (43, 503),
        (44, _ranged(_header(_acc(44), None))),
    )
    for n, header in headers:
        cik = _cik(n)
        router.add(
            _sub_url(cik),
            {"cik": cik, "filings": {"recent": _recent([(_acc(n), _at(n), date(2024, 3, 5))])}},
        )
        router.add(_header_url(cik, _acc(n)), header)
        f.want(cik, _acc(n))
    # Certain but not clean: CIK 46 also wants CIK 45's accession, which CIK 45
    # (earlier) fetches first, so 46's anchor set is known only on the main thread.
    f.plain(45)
    cik = _cik(46)
    rows = [(_acc(46), _at(460), date(2024, 3, 5)), (_acc(45), _at(450), date(2024, 3, 5))]
    router.add(_sub_url(cik), {"cik": cik, "filings": {"recent": _recent(rows)}})
    for accession, at, _ in rows:
        router.add(_header_url(cik, accession), _ranged(_header(accession, at)))
        f.want(cik, accession)
    return f


def _settings(path: Path, workers: int, **edgar: Any) -> Settings:
    edgar = {"retry_max_attempts": 1, **edgar}
    return edgar_settings(path, stamp_sgml_check=True, stamp_fetch_workers=workers, **edgar)


def _source(settings: Settings, router: EdgarRouter) -> EdgarFilingSource:
    return EdgarFilingSource(settings, client=router.client(), clock=lambda: CLOCK)


def _counts(source: EdgarFilingSource) -> dict[str, int]:
    return {
        name: value
        for name, value in vars(source).items()
        if isinstance(value, int) and not isinstance(value, bool)
    }


def _files(settings: Settings) -> dict[str, Any]:
    root = Path(settings.edgar.cache_dir)
    files = {p.name: json.loads(p.read_text()) for p in sorted(root.glob("stamps/*/*.json"))}
    unread = root / "sgml_unread" / "v1.json"
    if unread.exists():
        files["sgml_unread"] = json.loads(unread.read_text())
    return files


def _run(
    tmp_path: Path,
    workers: int,
    patch: Callable[[EdgarRouter], None] | None = None,
    **edgar: Any,
) -> Any:
    router = EdgarRouter()
    fixture = _fixture(router)
    if patch is not None:
        patch(router)
    settings = _settings(tmp_path / f"w{workers}", workers, **edgar)
    source = _source(settings, router)
    stamps = source._stamp(fixture.kept)
    return (
        {
            "stamps": stamps,
            "files": _files(settings),
            "counts": _counts(source),
            "failed": source.item_failed_ciks,
            "validation": sorted(map(repr, source.validation_failures)),
            "urls": Counter(router.urls),
        },
        source,
        router,
    )


def test_stamp_fetch_workers_defaults_to_four_and_is_bounded() -> None:
    assert Settings(_env_file=None).edgar.stamp_fetch_workers == 4
    for bad in (0, 9):
        with pytest.raises(ValueError):
            Settings(_env_file=None, edgar={"stamp_fetch_workers": bad})


def test_parallel_stamps_equal_the_sequential_path_exactly(tmp_path: Path) -> None:
    sequential, _, _ = _run(tmp_path, 1)
    parallel, source, _ = _run(tmp_path, 4)
    assert parallel == sequential
    assert source.stamp_prefetch_unused == 0
    assert source._stamp_prefetch == {}
    # The fixture exercises what it says it does.
    assert {_cik(3), _cik(40), _cik(43)} <= sequential["failed"].keys()
    assert sequential["failed"][_cik(40)].startswith("ValueError: submissions: answer is JSON null")
    assert sequential["counts"]["stamps_from_sgml"] == 2
    assert sequential["counts"]["stamps_reused"] == 2
    assert sequential["validation"]  # the undecodable body, recorded
    assert (
        sequential["urls"][f"https://data.sec.gov/submissions/CIK{_cik(6)}-submissions-001.json"]
        == 1
    )


def test_parallel_requests_really_overlap(tmp_path: Path) -> None:
    router = EdgarRouter()
    fixture = _fixture(router)
    lock = threading.Lock()
    state = {"now": 0, "max": 0}
    for url, inner in list(router._routes.items()):

        def slow(request: httpx.Request, inner: Any = inner) -> httpx.Response:
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            time.sleep(0.02)
            with lock:
                state["now"] -= 1
            return cast(httpx.Response, inner(request))

        router.add(url, slow)
    _source(_settings(tmp_path, 4), router)._stamp(fixture.kept)
    assert state["max"] >= 2


def test_a_pool_of_one_starts_no_thread_and_asks_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a pool of one must start no thread")

    monkeypatch.setattr(edgar_source, "ThreadPoolExecutor", refuse)
    router = EdgarRouter()
    f = Fixture(router)
    f.plain(1)
    f.plain(9)
    _source(_settings(tmp_path, 1), router)._stamp(f.kept)
    assert router.urls == [
        _sub_url(_cik(1)),
        _header_url(_cik(1), _acc(1)),
        _sub_url(_cik(9)),
        _header_url(_cik(9), _acc(9)),
    ]


class _FakeClock:
    """`edgar_raw`'s `time`, moved on by `sleep` (as in the #2932 pool test)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._now = 1000.0

    def monotonic(self) -> float:
        with self._lock:
            return self._now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            wake = self._now + max(seconds, 0.0)
        time.sleep(0.002)
        with self._lock:
            self._now = max(self._now, wake)


class _StampingLock:
    def __init__(self, limiter: Any) -> None:
        self._lock = threading.Lock()
        self._limiter = limiter
        self.stamps: list[float] = []

    def __enter__(self) -> None:
        self._lock.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.stamps.append(self._limiter._last_request_monotonic)
        self._lock.release()


def test_the_pool_never_exceeds_requests_per_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(edgar_raw, "time", _FakeClock())
    limiter = edgar_raw._RateLimiter()
    stamping = _StampingLock(limiter)
    limiter._lock = stamping  # type: ignore[assignment]
    monkeypatch.setattr(edgar_raw, "_LIMITER", limiter)
    router = EdgarRouter()
    fixture = _fixture(router)
    for url, inner in list(router._routes.items()):

        def slow(request: httpx.Request, inner: Any = inner) -> httpx.Response:
            time.sleep(0.005)
            return cast(httpx.Response, inner(request))

        router.add(url, slow)
    settings = edgar_settings(
        tmp_path, stamp_sgml_check=True, stamp_fetch_workers=4, requests_per_second=9.0
    )
    _source(settings, router)._stamp(fixture.kept)
    assert len(stamping.stamps) == len(router.urls) > 10
    gaps = [b - a for a, b in itertools.pairwise(stamping.stamps)]
    assert min(gaps) >= 1 / 9.0 - 1e-9


def test_workers_send_nothing_while_a_block_is_waited_out(tmp_path: Path) -> None:
    router = EdgarRouter()
    fixture = _fixture(router)
    sent: list[str] = []
    for url, inner in list(router._routes.items()):

        def checked(request: httpx.Request, inner: Any = inner) -> httpx.Response:
            if edgar_raw.rate_limit_blocked() and threading.current_thread().name.startswith(
                "edgar-stamp"
            ):
                sent.append(str(request.url))
            return cast(httpx.Response, inner(request))

        router.add(url, checked)
    edgar_raw._RATE_LIMIT_BLOCK.set()
    try:
        source = _source(_settings(tmp_path / "blocked", 4), router)
        stamps = source._stamp(fixture.kept)
    finally:
        edgar_raw._RATE_LIMIT_BLOCK.clear()
    sequential, _, seq_router = _run(tmp_path, 1)
    assert sent == []
    assert stamps == sequential["stamps"]
    assert Counter(router.urls) == Counter(seq_router.urls)


@pytest.mark.parametrize("workers", [1, 4])
def test_a_403_waited_out_reads_as_the_clean_sequential_run(tmp_path: Path, workers: int) -> None:
    """SEC's block (`403`) on one CIK's submissions, waited out and then served:
    the stamps, files and failures are a clean sequential run's, and the
    blocked request is sent exactly once more."""
    calls = {"n": 0}

    def block_once(router: EdgarRouter) -> None:
        url = _sub_url(_cik(9))
        served = router._routes[url]

        def blocked_once(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(403)
            return cast(httpx.Response, served(request))

        router.add(url, blocked_once)

    result, _, router = _run(
        tmp_path, workers, block_once, rate_limit_wait_seconds=0.05, retry_max_attempts=2
    )
    clean, _, clean_router = _run(tmp_path / "clean", 1, retry_max_attempts=2)
    assert calls["n"] == 2
    assert result["stamps"] == clean["stamps"]
    assert result["files"] == clean["files"]
    assert result["failed"] == clean["failed"]
    assert router.urls.count(_sub_url(_cik(9))) == 2
    assert Counter(router.urls) - Counter(clean_router.urls) == Counter({_sub_url(_cik(9)): 1})


@pytest.mark.parametrize("workers", [1, 4])
def test_the_outage_streak_stops_at_the_same_cik_in_order(tmp_path: Path, workers: int) -> None:
    router = EdgarRouter()
    fixture = Fixture(router)
    fixture.plain(1)
    for n in range(20, 26):  # six failing CIKs in a row
        router.add(_sub_url(_cik(n)), 503)
        fixture.want(_cik(n), _acc(n))
    fixture.plain(30)
    settings = _settings(tmp_path / f"w{workers}", workers, filename_fetch_outage_ciks=3)
    source = _source(settings, router)
    with pytest.raises(ItemOutageError) as raised:
        source._stamp(fixture.kept)
    assert _cik(22) in str(raised.value)
    assert list(source.item_failed_ciks) == [_cik(20), _cik(21), _cik(22)]
    assert _files(settings).keys() == {f"{_cik(1)}.json"}
    assert source._stamp_prefetch == {}


def test_a_running_prefetch_dropped_by_its_cik_is_still_waited_for(tmp_path: Path) -> None:
    """An unused prefetch still in flight when its CIK is done (its worker may
    be waiting SEC's block out) is kept: a later inline request refused unsent
    waits for it, then is asked again, instead of failing the run."""
    source = _source(_settings(tmp_path, 4), EdgarRouter())
    prefetch = edgar_source._StampPrefetch(source, [])
    source._stamp_pool_open = True
    running: Any = edgar_source.Future()
    assert running.set_running_or_notify_cancel()
    source._stamp_prefetch[("header", _cik(1))] = running
    prefetch.done(_cik(1))
    assert source._stamp_orphans == [running]

    threading.Timer(0.1, running.set_result, args=(edgar_source._NOT_PREFETCHED,)).start()
    calls = {"n": 0}

    def fetch() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            request = httpx.Request("GET", "https://data.sec.gov/x")
            raise edgar_raw.RateLimitRefusedError(
                "not sent", request=request, response=httpx.Response(403, request=request)
            )
        return "answer"

    started = time.monotonic()
    assert source._inline(fetch)() == "answer"
    assert time.monotonic() - started >= 0.09
    assert calls["n"] == 2
    assert source._stamp_orphans == []
    prefetch.close()
