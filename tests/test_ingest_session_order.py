"""The nightly session's source order and isolation (data-processing v2 DP1, #4058).

Historical maintenance never stops daily trading: a `locked`, `failed` or
gate-refused EDGAR chunk still lets the Alpaca prices and the FRED rows commit,
in the unchanged order `edgar`, `alpaca`, `fred`, `sec_forms`. A held SEC forms
lock records a `skipped` run row, and health reports it: not as a failure, and
not as a silent `ok`.
"""

from __future__ import annotations

import fcntl
import re
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
from pydantic import SecretStr
from test_ingest import (  # noqa: F401  (the autouse store guard)
    NOW,
    _filings,
    _new_gap_filing,
    _Prices,
    _run,
    _store_under_tmp,
)
from typer.testing import CliRunner

import tradepartner.ingest as ingest_module
from tradepartner import cli
from tradepartner.adapters.fixture_rates import FixtureRateSource
from tradepartner.adapters.rates import RateObservation
from tradepartner.config import Settings
from tradepartner.health import health_report, health_verdict, last_ingests
from tradepartner.ingest import FAILED, LOCKED, OK, SKIPPED, IngestResult
from tradepartner.store.db import StoreLockedError

Read = Callable[[str], list[tuple[Any, ...]]]

#: Tonight: Monday 2019-07-01, 22:00 ET. The baseline run at `NOW` (Friday
#: 2019-06-28's session) seeds the master and prices.
TONIGHT = datetime(2019, 7, 2, 2, 0, tzinfo=UTC)
OLD = RateObservation("DTB3", date(2019, 6, 26), 0.1, date(2019, 6, 26))
NEW = RateObservation("DTB3", date(2019, 6, 27), 0.2, date(2019, 6, 27))


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 1},
    )


@pytest.fixture
def read(settings: Settings) -> Iterator[Read]:
    def query(sql: str) -> list[tuple[Any, ...]]:
        with duckdb.connect(settings.store.path, read_only=True) as conn:
            conn.execute("SET TimeZone='UTC'")
            return conn.execute(sql).fetchall()

    yield query


def _seeded(settings: Settings) -> None:
    """A store with a master, the prior session's bars and one FRED observation."""
    first = _run(settings, now=NOW)
    assert first.ok, first.runs
    ingest_module.ingest_rates(
        settings, FixtureRateSource([OLD]), since=OLD.observation_date, clock=lambda: NOW
    )


def _sec_forms_on(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"events": settings.events.model_copy(update={"sec_forms_enabled": True})}
    )


def _assert_daily_committed(read: Read) -> None:
    """Tonight's (2019-07-01) alpaca bars and FRED observation are stored."""
    assert read(
        "SELECT count(*) FROM ingestion_runs WHERE source = 'alpaca' AND status = 'ok' "
        "AND chunk_cursor = '2019-07-01'"
    ) == [(1,)]
    assert read("SELECT count(*) FROM prices_daily WHERE session = DATE '2019-07-01'")[0][0] > 0
    assert read("SELECT count(*) FROM rates") == [(2,)]


def test_a_locked_edgar_still_commits_prices_and_fred(
    settings: Settings, read: Read, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seeded(settings)

    def locked(*_args: object, **_kwargs: object) -> None:
        raise StoreLockedError("could not acquire write lock: held by maintain")

    monkeypatch.setattr(ingest_module, "_prefetch", locked)
    result = _run(settings, source="all", rates=FixtureRateSource([NEW]), now=TONIGHT)
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", LOCKED),
        ("alpaca", OK),
        ("fred", OK),
    ]
    assert result.exit_code != 0  # the EDGAR chunk is still reported
    _assert_daily_committed(read)


def test_a_failed_edgar_still_commits_prices_and_fred(
    settings: Settings, read: Read, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seeded(settings)

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("submissions endpoint down")

    monkeypatch.setattr(ingest_module, "_prefetch", broken)
    result = _run(settings, source="all", rates=FixtureRateSource([NEW]), now=TONIGHT)
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", FAILED),
        ("alpaca", OK),
        ("fred", OK),
    ]
    _assert_daily_committed(read)


def test_a_gate_refused_edgar_still_commits_prices_and_fred(settings: Settings, read: Read) -> None:
    _seeded(settings)
    gated = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"incremental_index": True})}
    )
    result = _run(gated, source="all", rates=FixtureRateSource([NEW]), now=TONIGHT)
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", FAILED),
        ("alpaca", OK),
        ("fred", OK),
    ]
    assert "--rebuild-index" in result.runs[0].message
    _assert_daily_committed(read)


def test_the_order_is_unchanged_with_a_locked_edgar(
    settings: Settings, read: Read, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`edgar`, `alpaca`, `fred`, `sec_forms`: prices still follow tonight's EDGAR attempt."""
    enabled = _sec_forms_on(settings)
    _seeded(enabled)
    order: list[str] = []
    run_source = ingest_module._run_source

    def spy(name: str, *args: Any, **kwargs: Any) -> Any:
        order.append(name)
        if name == "edgar":
            return ingest_module.SourceRun(name, LOCKED, 0, "2019-07-01", "held")
        return run_source(name, *args, **kwargs)

    monkeypatch.setattr(ingest_module, "_run_source", spy)
    monkeypatch.setattr(ingest_module, "_with_sec_forms_lock", _recording_lock(order))
    result = _run(enabled, source="all", rates=FixtureRateSource([NEW]), now=TONIGHT)
    assert [run.source for run in result.runs] == ["edgar", "alpaca", "fred", "sec_forms"]
    assert order[:2] == ["edgar", "alpaca"]
    assert order.index("sec_forms_lock") > order.index("alpaca")
    _assert_daily_committed(read)


def _recording_lock(order: list[str]) -> Any:
    real = ingest_module._with_sec_forms_lock

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        order.append("sec_forms_lock")
        return real(*args, **kwargs)

    return wrapped


def test_the_order_is_unchanged_when_every_source_is_ok(settings: Settings) -> None:
    enabled = _sec_forms_on(settings)
    _seeded(enabled)
    result = _run(enabled, source="all", rates=FixtureRateSource([NEW]), now=TONIGHT)
    assert [(run.source, run.status) for run in result.runs] == [
        ("edgar", OK),
        ("alpaca", OK),
        ("fred", OK),
        ("sec_forms", OK),
    ]


def test_a_held_sec_forms_lock_records_skipped_and_health_reports_it(
    settings: Settings, read: Read
) -> None:
    enabled = _sec_forms_on(settings)
    _seeded(enabled)
    # The nightly's current step has its own lock since #4096; the history lock
    # (`.sec_forms.lock`) no longer skips it.
    lock_path = Path(f"{enabled.store.path}.sec_forms_current.lock")
    with lock_path.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        nightly = _run(enabled, filings=_filings(), source="all", now=TONIGHT)
    assert [(run.source, run.status) for run in nightly.runs] == [
        ("edgar", OK),
        ("alpaca", OK),
        ("sec_forms", SKIPPED),
    ]
    assert "lock held" in nightly.runs[-1].message
    # A skip is not a failure: the nightly's exit code and heartbeat stay green.
    assert nightly.ok and nightly.exit_code == 0
    assert read(
        "SELECT status, mode, chunk_cursor, message FROM ingestion_runs "
        "WHERE source = 'sec_forms' ORDER BY started_at"
    )[1:] == [(SKIPPED, "session", "2019-07-01", "sec_forms skipped: lock held")]

    t = TONIGHT + timedelta(minutes=5)
    with duckdb.connect(enabled.store.path, read_only=True) as conn:
        sec = next(i for i in last_ingests(conn, t) if i.source == "sec_forms")
        report = health_report(conn, t, enabled)
    # Not `ok` silently: the latest run reads `skipped` and never counts as an ok run.
    assert sec.latest_status == SKIPPED
    assert sec.last_ok_finished_at is not None and sec.last_ok_finished_at <= NOW
    assert report.skipped == ("sec_forms",)
    assert "skipped: sec_forms" in health_verdict(report)
    # Not a failure: no failing rule names it.
    assert not any("sec_forms" in name for name in report.failures)
    assert "sec_forms_stale" not in report.check_failures


def test_a_skipped_backfill_records_its_row(settings: Settings, read: Read) -> None:
    enabled = _sec_forms_on(settings)
    _seeded(enabled)
    lock_path = Path(f"{enabled.store.path}.sec_forms.lock")
    with lock_path.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        alone = ingest_module.ingest_sec_forms(enabled, _filings(), clock=lambda: TONIGHT)
    assert [(run.source, run.status) for run in alone.runs] == [("sec_forms", SKIPPED)]
    assert alone.exit_code == 0
    assert read(
        "SELECT status, mode FROM ingestion_runs WHERE source = 'sec_forms' ORDER BY started_at"
    ) == [(OK, "session"), (SKIPPED, "backfill")]


def test_skipped_is_not_a_failed_ingest_result() -> None:
    run = ingest_module.SourceRun("sec_forms", SKIPPED, 0, "c", "sec_forms skipped: lock held")
    assert IngestResult((run,)).ok
    assert not IngestResult((run, ingest_module.SourceRun("edgar", FAILED, 0, "c", "x"))).ok


def test_health_verdict_names_a_skipped_source_without_failing(settings: Settings) -> None:
    """With no `skipped` latest run, the verdict line says nothing about skips."""
    _seeded(settings)
    t = TONIGHT + timedelta(minutes=5)
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        report = health_report(conn, t, settings)
    assert report.skipped == ()
    assert "skipped" not in health_verdict(report)


def test_a_skip_never_hides_how_a_longer_run_ended(settings: Settings) -> None:
    """A backfill holds the lease from 18:00; the nightly skips at 20:00; the backfill
    fails at 02:00. Health shows the failure, not the skip (#4058)."""
    _seeded(settings)
    start = datetime(2019, 7, 1, 22, 0, tzinfo=UTC)
    rows = [
        ("long", start, start + timedelta(hours=8), FAILED, "backfill", "boom"),
        ("skip", start + timedelta(hours=2), start + timedelta(hours=2), SKIPPED, "session", "x"),
    ]
    with duckdb.connect(settings.store.path) as conn:
        for run_id, began, ended, status, mode, message in rows:
            conn.execute(
                "INSERT INTO ingestion_runs VALUES (?, ?, ?, ?, 'sec_forms', ?, 0, 'c', ?)",
                [run_id, began, ended, status, mode, message],
            )
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        during = next(
            i for i in last_ingests(conn, start + timedelta(hours=3)) if i.source == "sec_forms"
        )
        after = next(
            i for i in last_ingests(conn, start + timedelta(hours=9)) if i.source == "sec_forms"
        )
    # Before the backfill ended, the skip is the latest thing known.
    assert during.latest_status == SKIPPED
    # Once it ended, its failure is the latest run, not the earlier-written skip.
    assert (after.latest_status, after.latest_message) == (FAILED, "boom")


# --- EDGAR out of the price job (#4153) ----------------------------------------


def _edgar_broken(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any EDGAR fetch, statements included, raises: the price job must not reach one."""

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("EDGAR statements: 502 Bad Gateway")

    monkeypatch.setattr(ingest_module, "_prefetch", broken)


def test_the_price_session_without_edgar_commits_prices_and_exits_zero(
    settings: Settings, read: Read, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`edgar=False`: no EDGAR chunk and no row; prices and FRED commit; exit 0."""
    _seeded(settings)
    _edgar_broken(monkeypatch)
    result = _run(settings, source="all", edgar=False, rates=FixtureRateSource([NEW]), now=TONIGHT)
    assert [(run.source, run.status) for run in result.runs] == [("alpaca", OK), ("fred", OK)]
    assert result.ok and result.exit_code == 0
    assert read(
        "SELECT count(*) FROM ingestion_runs WHERE source = 'edgar' AND chunk_cursor = '2019-07-01'"
    ) == [(0,)]
    _assert_daily_committed(read)


def test_the_price_session_without_edgar_skips_sec_forms_too(settings: Settings) -> None:
    """SEC forms are an EDGAR leg (#3888): they run in the EDGAR job, not the price job."""
    enabled = _sec_forms_on(settings)
    _seeded(enabled)
    result = _run(enabled, source="all", edgar=False, rates=FixtureRateSource([NEW]), now=TONIGHT)
    assert [run.source for run in result.runs] == ["alpaca", "fred"]


def test_scheduled_ingest_with_edgar_down_still_pings_ok(
    settings: Settings, read: Read, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 18:30 job (`tradepartner ingest`, default config) never runs EDGAR, so an
    EDGAR statements failure leaves the price run `ok` and its heartbeat green."""
    assert settings.ingest.session_edgar is False
    _seeded(settings)
    keyed = settings.model_copy(
        update={
            "sec_edgar_user_agent": SecretStr("Test Owner test-owner-ua@example.com"),
            "alpaca_api_key": SecretStr("test-key-id"),
            "alpaca_api_secret": SecretStr("test-key-secret"),
        }
    )
    _edgar_broken(monkeypatch)
    pings: list[tuple[str, bool]] = []
    monkeypatch.setattr(cli.heartbeat, "ping", lambda _s, job, *, ok: pings.append((job, ok)))
    waited: list[list[str]] = []
    monkeypatch.setattr(
        cli, "wait_for_hosts", lambda hosts, **_k: waited.append(list(hosts)) or None
    )
    app = cli.make_app(
        settings=lambda: keyed, clock=lambda: TONIGHT, price_source=lambda _s: _Prices()
    )
    result = CliRunner().invoke(app, ["ingest"])
    assert result.exit_code == 0, result.output
    assert pings == [("ingest", True)]
    assert waited and not any(host.endswith("sec.gov") for host in waited[0])
    assert read("SELECT source, status FROM ingestion_runs WHERE chunk_cursor = '2019-07-01'") == [
        ("alpaca", OK)
    ]


def test_a_listing_the_later_edgar_job_adds_gets_its_missed_bar_next_night(
    settings: Settings, read: Read
) -> None:
    """Prices run before EDGAR now, so a name EDGAR lists after the price fetch has no
    bar for that session; the next price run fetches it (#2196's gap rule, #4153)."""
    x = "0000000003"
    first_day, second_day = date(2019, 7, 1), date(2019, 7, 2)
    first_at = datetime(2019, 7, 2, 2, tzinfo=UTC)
    second_at = datetime(2019, 7, 3, 2, tzinfo=UTC)
    new = _filings(**_new_gap_filing(x, f"{x}-19-000001", datetime(2019, 7, 1, 14, tzinfo=UTC)))
    assert _run(settings).ok
    assert _run(settings, now=first_at, source="all", edgar=False).ok
    edgar_job = _run(settings, now=first_at + timedelta(minutes=15), source="edgar", filings=new)
    assert edgar_job.ok, edgar_job.runs
    prices = _Prices()
    assert _run(settings, prices, now=second_at, source="all", edgar=False).ok
    assert ("bars", (x,), first_day, first_day) in prices.calls
    rows = read(
        f"SELECT session, known_at FROM prices_daily WHERE security_id = '{x}' ORDER BY session"
    )
    assert [day for day, _ in rows] == [first_day, second_day]
    assert rows[0][1] == second_at  # the gap bar is known when fetched, never earlier


def test_a_listing_stamped_before_the_price_run_but_committed_after_its_read_is_not_lost(
    settings: Settings, read: Read
) -> None:
    """An EDGAR job stamps its rows at its fetch time, before it waits for the store: a
    listing stamped before the price run finished but committed after its master read was
    never seen by that run, so the next run still fetches its missed bar (quant-auditor
    on #4156). The rule keys on what the price run read, not on when it finished."""
    x = "0000000003"
    first_day = date(2019, 7, 1)
    first_at = datetime(2019, 7, 2, 2, tzinfo=UTC)
    new = _filings(**_new_gap_filing(x, f"{x}-19-000001", datetime(2019, 7, 1, 14, tzinfo=UTC)))
    assert _run(settings).ok
    assert _run(settings, now=first_at, source="all", edgar=False).ok
    # Committed after the price run, stamped a minute before it began.
    late = _run(settings, now=first_at - timedelta(minutes=1), source="edgar", filings=new)
    assert late.ok, late.runs
    prices = _Prices()
    assert _run(settings, prices, now=first_at + timedelta(days=1), edgar=False).ok
    assert ("bars", (x,), first_day, first_day) in prices.calls


def test_master_seen_is_read_from_any_clause_and_falls_back_to_the_finish() -> None:
    """The gap-write recovery puts its notes before `master_seen=` (quant-auditor, #4156)."""
    seen = datetime(2019, 7, 2, 1, 30, tzinfo=UTC)
    done = datetime(2019, 7, 2, 2, 5, tzinfo=UTC)
    lead = f"master_seen={seen.isoformat()}; 5 bars"
    recovered = f"edgar-gap backfill skipped 2019-07-01: ValueError; {lead}"
    assert ingest_module._master_seen(lead, done) == seen
    assert ingest_module._master_seen(recovered, done) == seen
    assert ingest_module._master_seen("5 bars and 2 actions", done) == done
    assert ingest_module._master_seen(None, done) == done
    older = datetime(2019, 7, 1, 1, 30, tzinfo=UTC)
    assert ingest_module._master_seen(f"master_seen={older.isoformat()}; {lead}", done) == seen


def test_the_edgar_job_commits_prices_before_any_edgar_step() -> None:
    """#4153: after a sleep through 18:30 and 19:00 launchd fires both jobs at once, so the
    EDGAR job's first step is a price ingest (idempotent; a no-op on an ordinary night):
    EDGAR starts only once that evening's prices are committed."""
    import plistlib

    path = Path(__file__).resolve().parents[1] / "scripts/launchd/com.tradepartner.edgar.plist"
    job = plistlib.loads(path.read_bytes())
    shell = job["ProgramArguments"][-1]
    steps = [step.strip() for step in re.split(r";", shell)]
    commands = [step.split("tradepartner ", 1)[1] for step in steps if "tradepartner " in step]
    assert commands == [
        "ingest --source alpaca",
        "ingest --source edgar",
        "maintain --stage statements --max-minutes 30",
    ]
    # Sequential: every step runs whatever the one before did (`;`, never `&&` or `&`).
    assert "&" not in shell
    assert (job["StartCalendarInterval"]["Hour"], job["StartCalendarInterval"]["Minute"]) == (
        19,
        0,
    )


def test_the_edgar_jobs_no_op_price_step_hides_nothing_from_the_next_night(
    settings: Settings, read: Read
) -> None:
    """The 19:00 job's first step writes a second `ok` price row each night, usually a
    no-op (#4153). The readers keyed on the latest price run stay right: the paper
    run's last-ok floor is that row's finish (an `ok` row means the session's bars are
    stored), and the next night's gap scan still fetches the bar of a name EDGAR listed
    after both price rows."""
    from tradepartner.execution.wrapper import last_ok_price_ingest

    x = "0000000003"
    first_day = date(2019, 7, 1)
    first_at = datetime(2019, 7, 2, 2, tzinfo=UTC)
    no_op_at = first_at + timedelta(minutes=30)
    new = _filings(**_new_gap_filing(x, f"{x}-19-000001", datetime(2019, 7, 1, 14, tzinfo=UTC)))
    assert _run(settings).ok
    assert _run(settings, now=first_at, edgar=False).ok
    bars = read("SELECT count(*) FROM prices_daily")
    no_op = _run(settings, now=no_op_at, source="alpaca")
    assert [(run.source, run.status) for run in no_op.runs] == [("alpaca", OK)]
    assert read("SELECT count(*) FROM prices_daily") == bars  # nothing rewritten
    assert _run(settings, now=no_op_at + timedelta(minutes=5), source="edgar", filings=new).ok
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        assert last_ok_price_ingest(conn) == no_op_at
    prices = _Prices()
    assert _run(settings, prices, now=first_at + timedelta(days=1), edgar=False).ok
    assert ("bars", (x,), first_day, first_day) in prices.calls


def test_the_windowed_sec_forms_step_runs_in_the_edgar_job_not_the_price_job(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4096's current SEC forms step (Form 4 + 13D, the last N New York days) moves with
    EDGAR (#4153): the 19:00 job (`--source edgar`) runs it with the nightly window, the
    18:30 price job (`all`, EDGAR off) never does, and it is not lost in between."""
    enabled = _sec_forms_on(settings)
    _seeded(enabled)
    windows: list[object] = []
    real = ingest_module._ingest_13d_chunk

    def spy(*args: Any, **kwargs: Any) -> Any:
        windows.append(kwargs.get("window"))
        return real(*args, **kwargs)

    monkeypatch.setattr(ingest_module, "_ingest_13d_chunk", spy)
    prices = _run(enabled, source="all", edgar=False, now=TONIGHT)
    assert [run.source for run in prices.runs] == ["alpaca"]
    assert windows == []
    job = _run(enabled, source="edgar", now=TONIGHT + timedelta(minutes=30))
    assert [run.source for run in job.runs] == ["edgar", "sec_forms"]
    assert windows == [ingest_module.current_window(enabled, TONIGHT + timedelta(minutes=30))]
