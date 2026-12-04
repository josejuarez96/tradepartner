"""`tradepartner paper lots-reconcile` (Phase 4 plan T90; ADR 0010 amendment
2026-10-04): its flags, every exit code, and that it writes nothing.

The live store is a temp copy of the fixture universe (`STORE__PATH`, no
`.env`), with a window and one lot-ledger set appended the way
`execution.outcomes` writes them. The export parser is the real stub where a
test needs the refusal, and a parser returning typed rows elsewhere: the real
one is written once the owner's first export exists.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import httpx
import pytest
import typer
from typer.testing import CliRunner

from tradepartner import cli, heartbeat
from tradepartner.adapters.broker import OrderRequest, Side
from tradepartner.adapters.fake_broker import Expire, FakeBroker, PartialFill, SetPosition, Vanish
from tradepartner.cli_record import scrub_text
from tradepartner.config import Settings
from tradepartner.execution import ops, switch, true_up, window
from tradepartner.execution import report as paper_report
from tradepartner.execution import resume as paper_resume
from tradepartner.execution import run as paper_run
from tradepartner.execution import shakedown as paper_shakedown
from tradepartner.execution import slippage as paper_slippage
from tradepartner.execution.brokers import build_broker
from tradepartner.execution.lock import LockHeld, run_lock
from tradepartner.execution.lots_reconcile import BrokerLotRow
from tradepartner.execution.wrapper import WRITE_FAILED_EXIT_CODE
from tradepartner.store import journal, registry, schema
from tradepartner.store import migrate as store_migrate
from tradepartner.store.db import open_for_write
from tradepartner.store.journal import (
    DecisionRow,
    DisposalRow,
    LotRow,
    OrderEventRow,
    OrderRow,
    PaperRunResultRow,
    PaperRunRow,
    PaperWindowRow,
    PaperWindowStopRow,
    WashSaleFlagRow,
)
from tradepartner.store.schema import init_schema

ALPACA_KEY = "PK" + "T" * 20  # key-shaped for the scrub, not a real key
ALPACA_SECRET = "not-a-real-secret-" + "s" * 12
EXIT = cli.LOTS_RECONCILE_REFUSAL_EXIT
WINDOW_START = datetime(2026, 1, 2, 14, tzinfo=UTC)
SET_STAMP = datetime(2026, 12, 31, 22, tzinfo=UTC)
CUSIP = "98422D105"


#: The reviewed exam ledger `paper status` reads in these tests: empty, budget 4
#: (the committed file's values), whatever the checkout's git state.
EMPTY_LEDGER = 'budget = 4\nbudget_adr = "docs/decisions/0016.md#rule-5"\n'


@pytest.fixture(autouse=True)
def reviewed_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    """`paper status` reads `origin/main`'s ledger copy; pin it (plan T381a)."""
    monkeypatch.setattr(
        window,
        "read_ledger_texts",
        lambda root=None, *, fetch=True: window.LedgerTexts(EMPTY_LEDGER, EMPTY_LEDGER),
    )


@pytest.fixture(autouse=True)
def live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fixture_store_path: Path) -> Path:
    """The live store is the fixture copy; secrets are set so a leak is detectable."""
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("STORE__PATH", str(fixture_store_path))
    monkeypatch.setenv("ALPACA_API_KEY", ALPACA_KEY)
    monkeypatch.setenv("ALPACA_API_SECRET", ALPACA_SECRET)
    return fixture_store_path


@pytest.fixture
def export_file(tmp_path: Path) -> Path:
    path = tmp_path / "gains-2026.csv"
    path.write_text("Symbol,Date Sold,Quantity,Proceeds,Cost Basis,Wash Sale\nnot,a,known,format\n")
    return path


def _settings() -> Settings:
    return Settings(_env_file=None)


def _window(window_id: int | None, started: datetime) -> PaperWindowRow:
    return PaperWindowRow(
        window_id=window_id,
        hypothesis_id=1,
        first_rebalance_session=started.date(),
        account_id="PA1",
        starting_cash=100_000.0,
        starting_equity=100_000.0,
        code_version="test",
        started_at=started,
        frozen_json="{}",
        frozen_sha256="0" * 64,
        known_at=started,
        ingested_at=started,
    )


def _lot(lot_id: int, day: date, qty: float, basis: float) -> LotRow:
    at = datetime(day.year, day.month, day.day, 15, tzinfo=UTC)
    return LotRow(
        lot_id=lot_id,
        account_id="PA1",
        account_type="paper",
        account_owner="self",
        security_id="SEC_XYZ",
        symbol="XYZ",
        cusip=CUSIP,
        trade_at=at,
        trade_date_local=day,
        quantity=qty,
        cost_basis=basis,
        fill_id=lot_id,
        known_at=SET_STAMP,
        ingested_at=SET_STAMP,
    )


def _disposal(disposal_id: int, lot_id: int, day: date, proceeds: float, pnl: float) -> DisposalRow:
    return DisposalRow(
        disposal_id=disposal_id,
        lot_id=lot_id,
        account_id="PA1",
        trade_at=datetime(day.year, day.month, day.day, 15, tzinfo=UTC),
        trade_date_local=day,
        quantity=10.0,
        proceeds=proceeds,
        realised_pnl=pnl,
        tax_year=day.year,
        fill_id=100 + disposal_id,
        known_at=SET_STAMP,
        ingested_at=SET_STAMP,
    )


def _seed(path: Path, *, earlier_window: bool = False) -> None:
    """A window started 2026-01-02 and one ledger set: lot 1 sold at a loss
    on 2026-02-02 (100.00 disallowed by lot 2), lot 2 sold 2026-06-01. With
    `earlier_window`, an earlier window started 2025-03-03 and closed
    2026-01-02, whose lots the later window's rebuild replaced."""
    with open_for_write(_settings()) as conn:
        init_schema(conn)
        if earlier_window:
            first = journal.append(conn, _window(None, datetime(2025, 3, 3, 14, tzinfo=UTC)))
            assert first is not None
            journal.append(
                conn,
                PaperWindowStopRow(
                    window_id=first,
                    at=WINDOW_START - timedelta(hours=1),
                    state="closed",
                    known_at=WINDOW_START - timedelta(hours=1),
                    ingested_at=WINDOW_START - timedelta(hours=1),
                ),
            )
        journal.append(conn, _window(None, WINDOW_START))
        journal.append(conn, _lot(1, date(2026, 1, 5), 10.0, 1000.0))
        journal.append(conn, _lot(2, date(2026, 2, 10), 10.0, 950.0))
        journal.append(conn, _disposal(1, 1, date(2026, 2, 2), 900.0, -100.0))
        journal.append(conn, _disposal(2, 2, date(2026, 6, 1), 1100.0, 150.0))
        journal.append(
            conn,
            WashSaleFlagRow(
                disposal_id=1,
                replacement_lot_id=2,
                matched_quantity=10.0,
                disallowed_amount=100.0,
                scanned_at=SET_STAMP,
                known_at=SET_STAMP,
                ingested_at=SET_STAMP,
            ),
        )


def _row(day: date, proceeds: str, basis: str, box_1g: str = "0") -> BrokerLotRow:
    return BrokerLotRow(
        symbol="XYZ",
        cusip=CUSIP,
        trade_date=day,
        quantity=Decimal(10),
        proceeds=Decimal(proceeds),
        cost_basis=Decimal(basis),
        disallowed_loss=Decimal(box_1g),
    )


AGREEING = [
    _row(date(2026, 2, 2), "900.00", "1000.00", "100.00"),
    _row(date(2026, 6, 1), "1100.00", "950.00"),
]


def _parser(rows: list[BrokerLotRow]) -> Callable[[Path], list[BrokerLotRow]]:
    return lambda _path: list(rows)


class Out:
    def __init__(self, result: Any) -> None:
        self.exit_code: int = result.exit_code
        self.stdout: str = result.stdout
        self.output: str = result.output


def _cli(*args: str, rows: list[BrokerLotRow] | None = None) -> Out:
    app = cli.make_app() if rows is None else cli.make_app(parse_export=_parser(rows))
    result = CliRunner().invoke(app, list(args))
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        raise result.exception  # a crash is never a refusal
    out = Out(result)
    _, hits = scrub_text(out.output, secrets=[ALPACA_KEY, ALPACA_SECRET])
    assert hits == 0, out.output
    return out


def _reconcile(export: Path, year: int = 2026, rows: list[BrokerLotRow] | None = None) -> Out:
    return _cli(
        "paper", "lots-reconcile", "--export", str(export), "--tax-year", str(year), rows=rows
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- flags ------------------------------------------------------------------------


def test_the_parser_has_exactly_export_tax_year_and_book() -> None:
    group: Any = typer.main.get_command(cli.make_app())
    command = group.commands["paper"].commands["lots-reconcile"]
    options = {opt for param in command.params for opt in param.opts}

    assert options == {"--export", "--tax-year", "--book"}
    for flag in ("--fix", "--adjust", "--write", "--store-path", "--force"):
        assert flag not in options


def test_both_flags_are_required(export_file: Path) -> None:
    assert _cli("paper", "lots-reconcile", "--export", str(export_file)).exit_code == 2
    assert _cli("paper", "lots-reconcile", "--tax-year", "2026").exit_code == 2


def test_an_export_that_does_not_exist_is_a_usage_error(tmp_path: Path, live: Path) -> None:
    _seed(live)
    assert _reconcile(tmp_path / "missing.csv", rows=AGREEING).exit_code == 2


def test_the_exit_codes_are_distinct_and_never_zero() -> None:
    codes = [*EXIT.values(), cli.LOTS_RECONCILE_DIFFERENCE_EXIT]
    assert len(set(codes)) == len(codes)
    assert 0 not in codes and 1 not in codes and 2 not in codes


# --- refusals ---------------------------------------------------------------------


def test_a_malformed_export_is_refused_by_the_stub(export_file: Path, live: Path) -> None:
    _seed(live)

    out = _reconcile(export_file)

    assert out.exit_code == EXIT["unknown_export_format"], out.output
    assert "unknown export format" in out.output


def test_a_missing_store_is_refused(
    export_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("STORE__PATH", str(tmp_path / "nowhere.duckdb"))

    out = _reconcile(export_file, rows=AGREEING)

    assert out.exit_code == EXIT["no_store"], out.output
    assert not (tmp_path / "nowhere.duckdb").exists()


def test_no_window_is_refused(export_file: Path) -> None:
    out = _reconcile(export_file, rows=AGREEING)

    assert out.exit_code == EXIT["no_window"], out.output
    assert "no_window" in out.output


def test_a_store_without_the_journal_is_refused_as_no_window(export_file: Path, live: Path) -> None:
    with duckdb.connect(str(live)) as conn:
        conn.execute("DROP TABLE wash_sale_flags")

    out = _reconcile(export_file, rows=AGREEING)

    assert out.exit_code == EXIT["no_window"], out.output


def test_a_version_16_store_is_refused_as_schema_version(export_file: Path, live: Path) -> None:
    """A read-only paper command refuses an older journal before reading it."""
    with duckdb.connect(str(live)) as conn:
        conn.execute("UPDATE schema_version SET version = 16")
        conn.execute("ALTER TABLE orders DROP COLUMN book_id")

    out = _reconcile(export_file, rows=AGREEING)

    assert out.exit_code == EXIT["schema_version"], out.output
    assert f"store at schema 16, code at {schema.CURRENT_SCHEMA_VERSION}" in out.output


def test_a_locked_store_is_refused(export_file: Path, live: Path) -> None:
    _seed(live)
    writer = duckdb.connect(str(live))  # a read-write connection in this process
    try:
        out = _reconcile(export_file, rows=AGREEING)
    finally:
        writer.close()

    assert out.exit_code == EXIT["locked"], out.output


def test_no_disposals_in_the_tax_year_is_refused(export_file: Path, live: Path) -> None:
    _seed(live)

    out = _reconcile(export_file, year=2025, rows=[])

    assert out.exit_code == EXIT["no_disposals"], out.output
    assert "no disposal in tax year 2025" in out.output


def test_only_the_latest_ledger_set_is_compared(export_file: Path, live: Path) -> None:
    """An older set that disagrees (another basis, and a flag) is never read:
    the latest set, stamped later and flagless, is the one compared."""
    _seed(live)
    later = SET_STAMP + timedelta(hours=1)
    with open_for_write(_settings()) as conn:
        lot_ids = [
            journal.append(
                conn,
                replace(_lot(0, day, 10.0, basis), lot_id=None, known_at=later, ingested_at=later),
            )
            for day, basis in ((date(2026, 1, 5), 1000.0), (date(2026, 3, 20), 960.0))
        ]
        for lot_id, day, proceeds, pnl in (
            (lot_ids[0], date(2026, 2, 2), 900.0, -100.0),
            (lot_ids[1], date(2026, 6, 1), 1100.0, 140.0),
        ):
            assert lot_id is not None
            journal.append(
                conn,
                replace(
                    _disposal(0, lot_id, day, proceeds, pnl),
                    disposal_id=None,
                    known_at=later,
                    ingested_at=later,
                ),
            )
    rows = [
        _row(date(2026, 2, 2), "900.00", "1000.00"),
        _row(date(2026, 6, 1), "1100.00", "960.00"),
    ]

    out = _reconcile(export_file, rows=rows)

    assert out.exit_code == 0, out.output
    assert "matched: 2" in out.stdout
    # The older set's rows (basis 950, the 100.00 flag) would differ on both.
    assert _reconcile(export_file, rows=AGREEING).exit_code == cli.LOTS_RECONCILE_DIFFERENCE_EXIT


# --- results ----------------------------------------------------------------------


def test_a_matching_year_exits_zero(export_file: Path, live: Path) -> None:
    _seed(live)

    out = _reconcile(export_file, rows=AGREEING)

    assert out.exit_code == 0, out.output
    assert "matched: 2" in out.stdout
    assert "result: clean" in out.stdout
    assert "window 1" in out.stdout


def test_a_difference_exits_three_with_both_figures(export_file: Path, live: Path) -> None:
    _seed(live)
    rows = [AGREEING[0], _row(date(2026, 6, 1), "1099.50", "950.00")]

    out = _reconcile(export_file, rows=rows)

    assert out.exit_code == cli.LOTS_RECONCILE_DIFFERENCE_EXIT, out.output
    assert "difference: disposal 2" in out.stdout
    assert "proceeds broker 1099.50 ledger 1100.00" in out.stdout


def test_an_unmatched_row_on_either_side_exits_three(export_file: Path, live: Path) -> None:
    _seed(live)
    stray = _row(date(2026, 7, 1), "10.00", "10.00")

    out = _reconcile(export_file, rows=[AGREEING[0], stray])

    assert out.exit_code == cli.LOTS_RECONCILE_DIFFERENCE_EXIT, out.output
    assert "unmatched export row: XYZ" in out.stdout
    assert "unmatched ledger disposal: 2" in out.stdout


def test_zero_matched_rows_never_exits_zero(export_file: Path, live: Path) -> None:
    _seed(live)

    out = _reconcile(export_file, rows=[])

    assert out.exit_code == cli.LOTS_RECONCILE_DIFFERENCE_EXIT, out.output
    assert "matched: 0" in out.stdout


def test_a_carried_forward_basis_is_expected_not_a_difference(
    export_file: Path, live: Path
) -> None:
    _seed(live)
    rows = [AGREEING[0], _row(date(2026, 6, 1), "1100.00", "1050.00")]

    out = _reconcile(export_file, rows=rows)

    assert out.exit_code == 0, out.output
    assert "expected (carry-forward not modelled): disposal 2" in out.stdout
    assert "cost_basis broker 1050.00 ledger 950.00" in out.stdout


def test_export_rows_outside_the_tax_year_are_counted_not_compared(
    export_file: Path, live: Path
) -> None:
    _seed(live)

    out = _reconcile(export_file, rows=[*AGREEING, _row(date(2025, 12, 1), "1.00", "1.00")])

    assert out.exit_code == 0, out.output
    assert "outside tax year 2026, not compared: 1" in out.stdout


def test_a_tax_year_reaching_an_earlier_window_says_so(export_file: Path, live: Path) -> None:
    _seed(live, earlier_window=True)

    out = _reconcile(export_file, rows=AGREEING)

    assert out.exit_code == 0, out.output
    assert "the ledger of window 2" in out.stdout
    assert "also reaches window(s) 1" in out.stdout


def test_a_year_inside_the_window_names_no_earlier_window(export_file: Path, live: Path) -> None:
    _seed(live)

    out = _reconcile(export_file, rows=AGREEING)

    assert "also reaches" not in out.stdout


# --- no write ---------------------------------------------------------------------


def test_the_command_opens_the_store_read_only_and_writes_nothing(
    export_file: Path, live: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(live)
    store_before, export_before = _sha256(live), _sha256(export_file)
    opened: list[str] = []
    real = cli.open_read_only

    def read_only(settings: Settings) -> Any:
        opened.append("read_only")
        return real(settings)

    def for_write(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("paper lots-reconcile opened the store for writing")

    monkeypatch.setattr(cli, "open_read_only", read_only)
    monkeypatch.setattr(cli, "open_for_write", for_write)

    codes = [_reconcile(export_file, rows=rows).exit_code for rows in (AGREEING, [], [])]

    assert codes == [0, 3, 3]
    assert opened == ["read_only"] * 6  # schema check, then ledger, for each invocation
    assert _sha256(live) == store_before
    assert _sha256(export_file) == export_before


# --- the paper commands (plan T67) ------------------------------------------------
#
# Each command runs on the fixture store with the scripted fake injected through
# `make_app`'s `broker` parameter, never `build_broker`; the window is opened by
# `paper start` itself, so its `frozen_json` is the real freeze.

SESSION_CLOCK = datetime(2026, 10, 1, 14, tzinfo=UTC)  # 10:00 ET on a session
SATURDAY = datetime(2026, 10, 3, 14, tzinfo=UTC)
HOLDOUT_END = date(2026, 9, 30)  # a completed month-end at SESSION_CLOCK
LONG_REASON = "the owner's reason, long enough for the frozen minimum"
REFUSED = cli.PAPER_REFUSAL_EXIT["refused"]
NO_WINDOW = cli.PAPER_REFUSAL_EXIT["no_window"]
#: Every `paper` command's exact options (spec req 16: no endpoint, run-session,
#: store-path or bypass flag; `override --session` is the override's rebalance session).
PAPER_OPTIONS = {
    "cost": {"--book", "--window", "--through"},
    "start": {"--hypothesis", "--book", "--now"},
    "stop": {"--reason", "--book"},
    "run": {"--book"},
    "reconcile": {"--book"},
    "kill": {"--reason", "--book", "--all"},
    "resume": {
        "--reason",
        "--accept-broker-fills",
        "--accept-rejections",
        "--accept-fill-band",
        "--accept-fill-mismatch",
        "--book",
    },
    "report": {"--book"},
    "check": {"--book", "--verbose"},
    "status": {"--book", "--all"},
    "abandon": {"--reason", "--book"},
    "settle": {"--order", "--reason", "--book"},
    "true-up": {"--break", "--reverse", "--reason", "--book"},
    "override": {"--kind", "--session", "--name", "--reason", "--book"},
    "lots-reconcile": {"--export", "--tax-year", "--book"},
    "shakedown": {"--verbose"},
}


class _Clock:
    """The test's clock; `step` moves it on every reading (a real clock does),
    which `paper settle`'s later stamp needs."""

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.step = timedelta(0)

    def __call__(self) -> datetime:
        self.now += self.step
        return self.now


class _Factory:
    """The command's broker parameter: records every clock and book it is handed
    and returns one scripted fake on the test's clock."""

    def __init__(self, clock: _Clock) -> None:
        self.fake = FakeBroker(
            assets=FakeBroker.active_assets("SPY"),
            clock=clock,
            price_of=lambda _s: 100.0,
            auto_fill=False,
            account_id="PA1",
        )
        self.clocks: list[Any] = []
        self.books: list[str] = []

    def __call__(self, _settings: Settings, clock: Any, book_id: str) -> FakeBroker:
        self.clocks.append(clock)
        self.books.append(book_id)
        return self.fake


def _paper(clock: _Clock, factory: _Factory, *args: str) -> Out:
    app = cli.make_app(clock=clock, broker=factory)
    result = CliRunner().invoke(app, ["paper", *args])
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        raise result.exception  # a crash is never a refusal
    out = Out(result)
    _, hits = scrub_text(out.output, secrets=[ALPACA_KEY, ALPACA_SECRET])
    assert hits == 0, out.output
    return out


def _register_h1(tmp_path: Path, *, signed_off: bool, cadence: str = "month_end") -> None:
    s = _settings()
    with open_for_write(s) as conn:
        init_schema(conn)
        hyp = registry.register_hypothesis(
            conn,
            slug="h1",
            family="momentum",
            title="h1 title",
            doc_path="docs/hypotheses/h1.md",
            doc_sha256="d" * 64,
            params={
                "costs.per_side_bps": 15.0,
                "costs.commission_per_share": 0.0,
                "costs.commission_per_order": 0.0,
                "execution.fill_price": "close",
                "strategy.top_fraction": 0.1,
                "schedule.rebalance_cadence": cadence,
            },
            in_sample_start=date(2016, 1, 29),
            holdout_start=date(2023, 1, 3),
            holdout_end=HOLDOUT_END,
            registered_by="owner",
            settings=s,
        )
        if not signed_off:
            return
        handle = registry.open_trial(
            conn,
            hypothesis_id=hyp.hypothesis_id,
            kind="in_sample",
            start_session=date(2018, 1, 31),
            end_session=date(2022, 12, 30),
            data_cutoff=datetime(2026, 9, 25, 12, tzinfo=UTC),
            synthetic=False,
            run_by="test",
            settings=s,
            repo_dir=tmp_path,
        )
        assert registry.write_result(conn, handle, registry.ResultStatistics()) == "ok"
        registry.record_decision(
            conn,
            kind="gap_signoff",
            reason="accepted for the test",
            values={},
            hypothesis_id=hyp.hypothesis_id,
            trial_id=handle.trial_id,
        )


@pytest.fixture
def clock() -> _Clock:
    return _Clock(SESSION_CLOCK)


@pytest.fixture
def factory(clock: _Clock) -> _Factory:
    return _Factory(clock)


@pytest.fixture
def started(tmp_path: Path, clock: _Clock, factory: _Factory) -> None:
    """A window opened by `paper start` on a flat fake account."""
    _register_h1(tmp_path, signed_off=True)
    out = _paper(clock, factory, "start", "--hypothesis", "h1")
    assert out.exit_code == 0, out.output
    assert "window 1 open for 'h1'" in out.output


def _count(table: str) -> int:
    with duckdb.connect(_settings().store.path, read_only=True) as conn:
        found = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    assert found is not None
    return int(found[0])


def test_the_paper_parser_has_exactly_the_planned_flags() -> None:
    group: Any = typer.main.get_command(cli.make_app())
    paper = group.commands["paper"].commands
    assert set(paper) == set(PAPER_OPTIONS)
    for name, expected in PAPER_OPTIONS.items():
        options = {o for p in paper[name].params for o in (*p.opts, *p.secondary_opts)}
        assert options - {"--help"} == expected, name
        assert not {"--live", "--store-path", "--force", "--endpoint", "--paper"} & options
        if name != "override":
            assert "--session" not in options, name


@pytest.mark.parametrize("command", ["stop", "kill", "resume", "abandon", "override", "true-up"])
def test_a_missing_or_blank_reason_exits_non_zero_before_any_broker(
    command: str, clock: _Clock, factory: _Factory
) -> None:
    extra = {"override": ["--kind", "engage_kill_switch"], "true-up": ["--break", "1:SEC:1"]}.get(
        command, []
    )
    missing = _paper(clock, factory, command, *extra)
    blank = _paper(clock, factory, command, *extra, "--reason", "   ")
    assert missing.exit_code == cli.USAGE_ERROR
    assert blank.exit_code == cli.USAGE_ERROR
    assert "--reason must be non-blank" in blank.output
    assert factory.clocks == []


def test_true_up_reverse_requires_reason_and_excludes_break(
    clock: _Clock, factory: _Factory
) -> None:
    missing = _paper(clock, factory, "true-up", "--reverse", "1:SEC:1")
    blank = _paper(clock, factory, "true-up", "--reverse", "1:SEC:1", "--reason", "   ")
    both = _paper(
        clock,
        factory,
        "true-up",
        "--reverse",
        "1:SEC:1",
        "--break",
        "1:SEC:1",
        "--reason",
        LONG_REASON,
    )
    duplicate = _paper(
        clock,
        factory,
        "true-up",
        "--reverse",
        "1:SEC:1",
        "--reverse",
        "1:SEC:1",
        "--reason",
        LONG_REASON,
    )
    assert (missing.exit_code, blank.exit_code, both.exit_code, duplicate.exit_code) == (
        cli.USAGE_ERROR,
        cli.USAGE_ERROR,
        cli.USAGE_ERROR,
        cli.USAGE_ERROR,
    )
    assert factory.clocks == []


@pytest.mark.usefixtures("started")
def test_true_up_reverse_calls_reversal_and_prints_result(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    break_id = "1:SEC_SPY:1"
    stamp = datetime(2026, 10, 1, 14, 1, tzinfo=UTC)
    calls: list[tuple[str, str, str | None, Any, Any]] = []

    def reverse(
        settings: Settings,
        connect: Any,
        broker: Any,
        used_clock: Any,
        chosen_break: str,
        reason: str,
        *,
        book_id: str | None = None,
    ) -> true_up.TrueUpResult:
        calls.append((chosen_break, reason, book_id, broker, used_clock))
        assert isinstance(settings, Settings)
        assert callable(connect)
        return true_up.TrueUpResult(chosen_break, 23, (41, 42), stamp)

    monkeypatch.setattr(cli.paper_true_up, "reverse", reverse)
    out = _paper(clock, factory, "true-up", "--reverse", break_id, "--reason", LONG_REASON)

    assert out.exit_code == 0, out.output
    assert calls == [(break_id, LONG_REASON, "main", factory.fake, clock)]
    assert "paper true-up: 1:SEC_SPY:1 reopened (event 23, adjustments 41, 42," in out.output
    assert "at 2026-10-01 14:01:00+00:00)" in out.output


def test_paper_start_before_a_gap_signoff_is_refused(
    tmp_path: Path, clock: _Clock, factory: _Factory
) -> None:
    _register_h1(tmp_path, signed_off=False)
    out = _paper(clock, factory, "start", "--hypothesis", "h1")
    assert out.exit_code == REFUSED
    assert "refused: gap_signoff" in out.output
    assert _count("paper_windows") == 0


def test_paper_start_refuses_an_unknown_hypothesis(clock: _Clock, factory: _Factory) -> None:
    out = _paper(clock, factory, "start", "--hypothesis", "nope")
    assert out.exit_code == REFUSED
    assert "unknown_hypothesis" in out.output


def test_paper_run_with_no_window_exits_no_window_with_no_broker_call(
    clock: _Clock, factory: _Factory
) -> None:
    out = _paper(clock, factory, "run")
    assert out.exit_code == 1  # the runbook's table: `no_window` exits CRASH_EXIT_CODE
    assert "paper run: no_window" in out.output
    assert factory.fake.calls == ()
    assert _count("paper_runs") == 0


@pytest.mark.parametrize(
    "args",
    [
        ("stop", "--reason", LONG_REASON),
        ("kill", "--reason", LONG_REASON),
        ("resume", "--reason", LONG_REASON),
        ("abandon", "--reason", LONG_REASON),
        ("reconcile",),
        ("override", "--kind", "engage_kill_switch", "--reason", LONG_REASON),
    ],
)
def test_every_window_command_with_no_window_exits_no_window(
    args: tuple[str, ...], clock: _Clock, factory: _Factory
) -> None:
    out = _paper(clock, factory, *args)
    assert out.exit_code == NO_WINDOW, out.output
    assert "no_window" in out.output
    assert factory.fake.calls == ()


@pytest.mark.parametrize("command", ["report", "check"])
def test_report_and_check_with_no_window_fail(
    command: str, clock: _Clock, factory: _Factory
) -> None:
    out = _paper(clock, factory, command)
    assert out.exit_code == 1
    assert "no paper window" in out.output


def test_paper_status_with_no_window_exits_zero(clock: _Clock, factory: _Factory) -> None:
    out = _paper(clock, factory, "status")
    assert out.exit_code == 0
    assert "no paper window yet" in out.output


@pytest.mark.usefixtures("started")
def test_paper_run_reads_invoked_by_on_a_non_session_day(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    monkeypatch.setenv("TRADEPARTNER_INVOKED_BY", "scheduler")
    clock.now = SATURDAY
    out = _paper(clock, factory, "run")
    assert out.exit_code == 0
    assert "paper run: no_session" in out.output
    with duckdb.connect(_settings().store.path, read_only=True) as conn:
        assert conn.execute("SELECT invoked_by FROM paper_runs").fetchall() == [("scheduler",)]


HEARTBEAT_URL = "https://hc-ping.example.com/paper-secret-uuid"


def _heartbeat_calls(monkeypatch: pytest.MonkeyPatch, *, raises: bool = False) -> list[str]:
    """Set the paper check URL and record every ping (no network); optionally time out."""
    monkeypatch.setenv("ALERT_HEARTBEAT_URL_PAPER", HEARTBEAT_URL)
    calls: list[str] = []

    def fake(url: str, timeout: float) -> Any:
        calls.append(url)
        if raises:
            raise TimeoutError(url)
        return httpx.Response(200, request=httpx.Request("GET", url))

    monkeypatch.setattr(heartbeat, "_get", fake)
    return calls


@pytest.mark.usefixtures("started")
def test_paper_run_ok_pings_the_plain_heartbeat_url(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    calls = _heartbeat_calls(monkeypatch)
    clock.now = SATURDAY
    out = _paper(clock, factory, "run")
    assert out.exit_code == 0
    assert calls == [HEARTBEAT_URL]


def test_paper_run_non_zero_pings_fail_and_keeps_its_exit_code(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    calls = _heartbeat_calls(monkeypatch)
    out = _paper(clock, factory, "run")  # no window: exits 1
    assert out.exit_code == 1
    assert calls == [HEARTBEAT_URL + "/fail"]


def test_paper_run_exit_code_and_output_survive_a_ping_that_times_out(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    calls = _heartbeat_calls(monkeypatch, raises=True)
    out = _paper(clock, factory, "run")
    assert out.exit_code == 1
    assert calls and "paper-secret-uuid" not in out.output


@pytest.mark.usefixtures("started")
def test_paper_run_write_failure_exit_3_still_reaches_the_caller_with_a_fail_ping(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    calls = _heartbeat_calls(monkeypatch)

    def halt(*_a: Any, **_k: Any) -> Any:
        raise SystemExit(WRITE_FAILED_EXIT_CODE)

    monkeypatch.setattr(paper_run, "tracking_run", halt)
    out = _paper(clock, factory, "run", "--book", "main")
    assert out.exit_code == WRITE_FAILED_EXIT_CODE == 3
    assert calls == [HEARTBEAT_URL + "/fail"]


def test_paper_run_without_a_heartbeat_url_makes_no_call(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    calls = _heartbeat_calls(monkeypatch)
    monkeypatch.delenv("ALERT_HEARTBEAT_URL_PAPER")
    _paper(clock, factory, "run")
    assert calls == []


@pytest.mark.usefixtures("started")
def test_paper_run_builds_the_wrapper_and_the_broker_on_one_clock(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    """The composition-level identity test (ADR 0007 point 5)."""
    wrapper_clocks: list[Any] = []

    class Recorder:
        def __init__(self, broker: Any, wrapper_clock: Any, *_args: Any, **_kw: Any) -> None:
            wrapper_clocks.append(wrapper_clock)
            raise RuntimeError("stop after the composition")

    monkeypatch.setattr(paper_run, "RiskGatedBroker", Recorder)
    factory.clocks.clear()
    out = _paper(clock, factory, "run")
    assert out.exit_code == 1
    assert "stop after the composition" in out.output
    assert factory.clocks == [clock]
    assert wrapper_clocks == [clock]
    assert factory.clocks[0] is wrapper_clocks[0] is clock


@pytest.mark.usefixtures("started")
def test_override_refuses_a_reason_under_the_frozen_minimum(
    clock: _Clock, factory: _Factory
) -> None:
    short = _paper(clock, factory, "override", "--kind", "engage_kill_switch", "--reason", "short")
    assert short.exit_code == REFUSED
    assert "refused: reason" in short.output
    assert _count("overrides") == 0
    ok = _paper(clock, factory, "override", "--kind", "engage_kill_switch", "--reason", LONG_REASON)
    assert ok.exit_code == 0, ok.output
    assert "override 1 written" in ok.output


def test_daily_exclude_override_warns_when_it_will_run(
    tmp_path: Path, clock: _Clock, factory: _Factory
) -> None:
    _register_h1(tmp_path, signed_off=True, cadence="daily")
    started = _paper(clock, factory, "start", "--hypothesis", "h1")
    assert started.exit_code == 0, started.output
    written = _paper(
        clock,
        factory,
        "override",
        "--kind",
        "exclude_name",
        "--session",
        "2026-10-02",
        "--name",
        "SEC_SPY",
        "--reason",
        LONG_REASON,
    )
    assert written.exit_code == 0, written.output
    assert "override 1 written (exclude_name)" in written.output
    assert "takes effect at the next session's run" in written.output
    assert _count("overrides") == 1


@pytest.mark.usefixtures("started")
def test_kill_then_stop_is_refused_and_status_shows_the_switch(
    clock: _Clock, factory: _Factory
) -> None:
    assert _paper(clock, factory, "kill", "--reason", LONG_REASON).exit_code == 0
    stop = _paper(clock, factory, "stop", "--reason", LONG_REASON)
    assert stop.exit_code == REFUSED
    assert "refused: kill_switch" in stop.output
    status = _paper(clock, factory, "status")
    assert status.exit_code == 0
    assert "kill switch engaged" in status.output


@pytest.mark.usefixtures("started")
def test_stop_reconcile_resume_abandon_and_check_on_an_open_window(
    clock: _Clock, factory: _Factory
) -> None:
    reconcile = _paper(clock, factory, "reconcile")
    assert reconcile.exit_code == 0, reconcile.output
    assert "paper reconcile: ok" in reconcile.output
    resume = _paper(clock, factory, "resume", "--reason", LONG_REASON)
    assert resume.exit_code == 0, resume.output
    assert "paper resume: not_engaged" in resume.output
    check = _paper(clock, factory, "check")
    assert check.exit_code == 1  # nothing executed yet
    assert "FAIL rebalance_count" in check.output
    stop = _paper(clock, factory, "stop", "--reason", LONG_REASON)
    assert stop.exit_code == 0, stop.output
    assert "paper stop: requested" in stop.output
    abandon = _paper(clock, factory, "abandon", "--reason", LONG_REASON)
    assert abandon.exit_code == 0, abandon.output
    assert "paper abandon: abandoned" in abandon.output
    assert _paper(clock, factory, "run").exit_code == 1  # no window: `no_window`


def _downgrade_to_34(path: Path) -> None:
    """Recreate the additive version-34 boundary after the fixture is seeded."""
    with duckdb.connect(str(path)) as conn:
        conn.execute("DROP TABLE mergers")
        conn.execute("DELETE FROM schema_version")
        conn.execute(
            "INSERT INTO schema_version (version, applied_at) "
            "VALUES (34, TIMESTAMPTZ '2026-10-19 20:00:00+00')"
        )


@pytest.mark.usefixtures("started")
def test_resume_migrates_old_store_before_journaling(
    live: Path, clock: _Clock, factory: _Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _paper(clock, factory, "kill", "--reason", LONG_REASON).exit_code == 0
    _downgrade_to_34(live)
    monkeypatch.setattr(schema, "_ALLOW_MIGRATION", False)

    out = _paper(clock, factory, "resume", "--reason", LONG_REASON)

    assert out.exit_code == 0, out.output
    with duckdb.connect(str(live), read_only=True) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone() == (
            schema.CURRENT_SCHEMA_VERSION,
        )
        assert conn.execute("SELECT COUNT(*) FROM mergers").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM resume_invocations").fetchone() == (1,)


@pytest.mark.usefixtures("started")
def test_resume_migration_failure_precedes_journal_and_broker(
    live: Path, clock: _Clock, factory: _Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _paper(clock, factory, "kill", "--reason", LONG_REASON).exit_code == 0
    _downgrade_to_34(live)
    calls_before = factory.fake.calls

    monkeypatch.setattr(schema, "_ALLOW_MIGRATION", False)

    def fail_migration(_settings: Settings) -> None:
        raise schema.SchemaVersionError("migration failed")

    monkeypatch.setattr(store_migrate, "migrate", fail_migration)
    out = _paper(clock, factory, "resume", "--reason", LONG_REASON)

    assert out.exit_code == REFUSED
    assert "migration failed" in out.output
    assert factory.fake.calls == calls_before
    with duckdb.connect(str(live), read_only=True) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone() == (34,)
        assert conn.execute("SELECT COUNT(*) FROM resume_invocations").fetchone() == (0,)


@pytest.mark.usefixtures("started")
@pytest.mark.parametrize(
    "args",
    [
        ("start", "--hypothesis", "h1"),
        ("stop", "--reason", LONG_REASON),
        ("run",),
        ("reconcile",),
        ("resume", "--reason", LONG_REASON),
        ("abandon", "--reason", LONG_REASON),
        ("settle", "--order", "order-1", "--reason", LONG_REASON),
        ("override", "--kind", "exclude_name", "--reason", LONG_REASON),
        ("override", "--kind", "keep_name", "--reason", LONG_REASON),
    ],
)
def test_paper_write_commands_refuse_when_migration_refuses(
    live: Path,
    clock: _Clock,
    factory: _Factory,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
) -> None:
    _downgrade_to_34(live)
    monkeypatch.setattr(schema, "_ALLOW_MIGRATION", False)

    def refuse(_settings: Settings) -> None:
        raise schema.SchemaMigrationRequiredError("migration refused")

    monkeypatch.setattr(store_migrate, "migrate", refuse)
    calls_before = factory.fake.calls
    out = _paper(clock, factory, *args)
    assert out.exit_code == REFUSED, (args, out.output)
    assert "migration refused" in out.output
    assert factory.fake.calls == calls_before
    with duckdb.connect(str(live), read_only=True) as conn:
        assert schema.stored_version(conn) == 34


@pytest.mark.usefixtures("started")
def test_read_only_paper_command_refuses_old_store_without_writing(
    live: Path, clock: _Clock, factory: _Factory
) -> None:
    _downgrade_to_34(live)
    before = _sha256(live)
    calls_before = factory.fake.calls

    out = _paper(clock, factory, "status")

    assert out.exit_code == REFUSED
    assert f"store at schema 34, code at {schema.CURRENT_SCHEMA_VERSION}" in out.output
    assert "tradepartner ingest" in out.output
    assert _sha256(live) == before
    assert factory.fake.calls == calls_before


@pytest.mark.usefixtures("started")
@pytest.mark.parametrize(
    "args", [("report",), ("check",), ("shakedown",), ("status",), ("lots-reconcile",)]
)
def test_read_only_paper_commands_refuse_older_store(
    live: Path,
    export_file: Path,
    clock: _Clock,
    factory: _Factory,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
) -> None:
    _downgrade_to_34(live)
    monkeypatch.setattr(schema, "_ALLOW_MIGRATION", False)
    before = _sha256(live)
    command_args = (
        (*args, "--export", str(export_file), "--tax-year", "2025")
        if args[0] == "lots-reconcile"
        else args
    )
    out = _paper(clock, factory, *command_args)
    expected = EXIT["schema_version"] if args[0] == "lots-reconcile" else REFUSED
    assert out.exit_code == expected, (args, out.output)
    assert _sha256(live) == before


@pytest.mark.usefixtures("started")
def test_kill_engages_even_when_migration_raises(
    live: Path, clock: _Clock, factory: _Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _downgrade_to_34(live)

    def fail_migration(_conn: duckdb.DuckDBPyConnection) -> None:
        raise schema.SchemaVersionError("migration failed")

    monkeypatch.setattr(schema, "init_schema", fail_migration)
    out = _paper(clock, factory, "kill", "--reason", LONG_REASON)

    assert out.exit_code == 0, out.output
    assert _count("kill_switch") == 1


@pytest.mark.usefixtures("started")
def test_kill_switch_override_survives_migration_failure(
    live: Path, clock: _Clock, factory: _Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _downgrade_to_34(live)

    def fail_migration(_conn: duckdb.DuckDBPyConnection) -> None:
        raise schema.SchemaVersionError("migration failed")

    monkeypatch.setattr(schema, "init_schema", fail_migration)
    out = _paper(
        clock, factory, "override", "--kind", "engage_kill_switch", "--reason", LONG_REASON
    )

    assert out.exit_code == 0, out.output
    assert _count("overrides") == 1


@pytest.mark.usefixtures("started")
@pytest.mark.parametrize(
    "args",
    [
        ("kill", "--reason", LONG_REASON),
        ("kill", "--all", "--reason", LONG_REASON),
        ("override", "--kind", "engage_kill_switch", "--reason", LONG_REASON),
    ],
)
def test_emergency_paper_commands_skip_migration(
    live: Path,
    clock: _Clock,
    factory: _Factory,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
) -> None:
    _downgrade_to_34(live)
    monkeypatch.setattr(schema, "_ALLOW_MIGRATION", False)
    monkeypatch.setattr(store_migrate, "migrate", lambda _: pytest.fail("migration called"))
    out = _paper(clock, factory, *args)
    assert out.exit_code == 0, (args, out.output)
    with duckdb.connect(str(live), read_only=True) as conn:
        assert schema.stored_version(conn) == 34


@pytest.mark.usefixtures("started")
def test_kill_engages_on_store_newer_than_code(
    live: Path, clock: _Clock, factory: _Factory
) -> None:
    with duckdb.connect(str(live)) as conn:
        conn.execute("UPDATE schema_version SET version = ?", [schema.CURRENT_SCHEMA_VERSION + 1])

    out = _paper(clock, factory, "kill", "--reason", LONG_REASON)

    assert out.exit_code == 0, out.output
    assert _count("kill_switch") == 1


@pytest.mark.usefixtures("started")
def test_paper_run_help_does_not_migrate_old_store(
    live: Path, clock: _Clock, factory: _Factory
) -> None:
    _downgrade_to_34(live)
    out = _paper(clock, factory, "run", "--help")

    assert out.exit_code == 0, out.output
    with duckdb.connect(str(live), read_only=True) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone() == (34,)


@pytest.mark.usefixtures("started")
def test_read_only_paper_command_names_newer_store(
    live: Path, clock: _Clock, factory: _Factory
) -> None:
    with duckdb.connect(str(live)) as conn:
        conn.execute("UPDATE schema_version SET version = ?", [schema.CURRENT_SCHEMA_VERSION + 1])

    out = _paper(clock, factory, "status")

    assert out.exit_code == REFUSED
    assert (
        f"store at schema {schema.CURRENT_SCHEMA_VERSION + 1} is newer than this code "
        f"({schema.CURRENT_SCHEMA_VERSION}): update the code"
    ) in out.output


def test_a_broker_that_cannot_be_built_fails_scrubbed(clock: _Clock) -> None:
    def broken(_settings: Settings, _clock: Any, _book: str) -> FakeBroker:
        raise RuntimeError(f"no paper client for key {ALPACA_KEY} / {ALPACA_SECRET}")

    for args in (("run",), ("reconcile",), ("stop", "--reason", LONG_REASON)):
        result = CliRunner().invoke(cli.make_app(clock=clock, broker=broken), ["paper", *args])
        assert result.exit_code == 1, (args, result.output)
        assert "RuntimeError" in result.output
        assert scrub_text(result.output, secrets=[ALPACA_KEY, ALPACA_SECRET])[1] == 0


def test_a_crash_prints_its_scrubbed_traceback_on_stderr(clock: _Clock) -> None:
    def _deep() -> None:
        raise RuntimeError(f"no paper client for key {ALPACA_KEY} / {ALPACA_SECRET}")

    def broken(_settings: Settings, _clock: Any, _book: str) -> FakeBroker:
        _deep()
        raise AssertionError("unreachable")

    for args in (
        ("run",),
        ("run", "--book", "main"),
        ("reconcile",),
        ("stop", "--reason", LONG_REASON),
    ):
        result = CliRunner().invoke(cli.make_app(clock=clock, broker=broken), ["paper", *args])
        assert result.exit_code == 1, (args, result.output)
        assert "Traceback (most recent call last)" in result.stderr, args
        assert "in _deep" in result.stderr, args
        # The first stderr line is unchanged; the traceback comes after it.
        assert result.stderr.index("failed: RuntimeError") < result.stderr.index("Traceback"), args
        assert "Traceback" not in result.stdout, args
        assert scrub_text(result.output, secrets=[ALPACA_KEY, ALPACA_SECRET])[1] == 0, args


def test_the_traceback_scrub_covers_a_secret_in_any_case_and_repr_escaped(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A traceback prints `repr()` text and every chained cause, so the exact-match
    scrub is not enough: a secret holding a quote or a backslash is printed escaped,
    and a library may change its case (safety review of #3621)."""
    secret = "we'ird\\Secret-" + "v" * 12
    settings = Settings(_env_file=None, alpaca_api_key=ALPACA_KEY, alpaca_api_secret=secret)
    try:
        try:
            raise ValueError(("login refused", secret))  # the tuple prints the secret's repr
        except ValueError as inner:
            raise RuntimeError(f"auth header {secret.upper()}") from inner
    except RuntimeError as exc:
        cli._echo_traceback(exc, settings)
    err = capsys.readouterr().err
    assert "Traceback (most recent call last)" in err
    assert "login refused" in err and "auth header" in err
    for form in (secret, repr(secret)[1:-1], secret.upper()):
        assert form.lower() not in err.lower(), form


def test_a_refusal_prints_no_traceback(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    def held(*_args: Any, **_kwargs: Any) -> None:
        raise LockHeld("another run holds the lock")

    monkeypatch.setattr(cli.reconcile_run, "reconcile_command", held)
    result = CliRunner().invoke(cli.make_app(clock=clock, broker=factory), ["paper", "reconcile"])
    assert result.exit_code == cli.PAPER_REFUSAL_EXIT["locked"] == 5, result.output
    assert "refused: locked" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.usefixtures("started")
def test_paper_kill_exits_write_failed_when_its_row_cannot_be_written(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    monkeypatch.setattr(switch, "engage", lambda *_a, **_k: switch.WriteFailed("store gone"))
    out = _paper(clock, factory, "kill", "--reason", LONG_REASON)
    assert out.exit_code == WRITE_FAILED_EXIT_CODE == 3
    assert "NOT engaged" in out.output


def test_paper_run_passes_the_halt_paths_write_failed_exit_through(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    def halted(*_args: Any, **_kwargs: Any) -> None:
        raise SystemExit(WRITE_FAILED_EXIT_CODE)

    monkeypatch.setattr(paper_run, "tracking_run", halted)
    assert _paper(clock, factory, "run").exit_code == WRITE_FAILED_EXIT_CODE


@pytest.mark.usefixtures("started")
def test_commands_under_a_held_run_lock_exit_locked(clock: _Clock, factory: _Factory) -> None:
    before = factory.fake.calls  # `paper start`'s reads
    with run_lock(_settings()):
        stop = _paper(clock, factory, "stop", "--reason", LONG_REASON)
        reconcile = _paper(clock, factory, "reconcile")
        run = _paper(clock, factory, "run")
    assert stop.exit_code == reconcile.exit_code == cli.PAPER_REFUSAL_EXIT["locked"]
    assert "refused: locked" in stop.output
    assert run.exit_code == 1  # the runbook's table: `locked` exits CRASH_EXIT_CODE
    assert "paper run: locked" in run.output
    assert factory.fake.calls == before


@pytest.mark.parametrize(
    ("flags", "accepted", "band", "mismatch"),
    [
        ((), False, False, False),
        (("--accept-rejections",), True, False, False),
        (("--accept-fill-band",), False, True, False),
        (("--accept-fill-mismatch",), False, False, True),
    ],
)
def test_resume_passes_the_owners_flags_on_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    clock: _Clock,
    factory: _Factory,
    flags: tuple[str, ...],
    accepted: bool,
    band: bool,
    mismatch: bool,
) -> None:
    seen: list[tuple[Any, ...]] = []

    def recording(*args: Any, **kwargs: Any) -> Any:
        seen.append((args[5], kwargs))
        return paper_resume.ResumeOutcome(paper_resume.RELEASED, 1)

    monkeypatch.setattr(paper_resume, "resume", recording)
    out = _paper(clock, factory, "resume", "--reason", LONG_REASON, *flags)
    assert out.exit_code == 0, out.output
    assert seen == [
        (
            False,
            {
                "accept_rejections": accepted,
                "accept_fill_band": band,
                "accept_fill_mismatch": mismatch,
                "book_id": "main",
            },
        )
    ]


@pytest.mark.parametrize(
    "flag", ["--accept-rejections", "--accept-fill-band", "--accept-fill-mismatch"]
)
def test_accept_rejections_is_a_plain_off_by_default_flag(flag: str) -> None:
    group: Any = typer.main.get_command(cli.make_app())
    resume_command = group.commands["paper"].commands["resume"]
    (param,) = [p for p in resume_command.params if flag in p.opts]
    assert param.opts == [flag]
    assert param.secondary_opts == []
    assert param.default is False
    assert param.envvar is None
    assert param.callback is None
    assert param.allow_from_autoenv is False


def test_accept_rejections_ignores_an_auto_envvar_prefix(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    seen: list[Any] = []

    def recording(*_args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return paper_resume.ResumeOutcome(paper_resume.RELEASED, 1)

    monkeypatch.setattr(paper_resume, "resume", recording)
    monkeypatch.setenv("TP_PAPER_RESUME_ACCEPT_REJECTIONS_FLAG", "1")
    monkeypatch.setenv("TP_PAPER_RESUME_ACCEPT_FILL_BAND_FLAG", "1")
    monkeypatch.setenv("TP_PAPER_RESUME_ACCEPT_FILL_MISMATCH_FLAG", "1")
    app = cli.make_app(clock=clock, broker=factory)
    result = CliRunner().invoke(
        app, ["paper", "resume", "--reason", LONG_REASON], auto_envvar_prefix="TP"
    )
    assert result.exit_code == 0, result.output
    assert seen == [
        {
            "accept_rejections": False,
            "accept_fill_band": False,
            "accept_fill_mismatch": False,
            "book_id": "main",
        }
    ]


# --- `--book` and the multi-book `paper run` (ADR 0017 B.2 to B.5; plan T155b) -----------

#: Every command that takes `--book` here (T156 owns `report`, `check` and `status`),
#: with the other arguments it needs.
BOOK_COMMANDS: dict[str, tuple[str, ...]] = {
    "start": ("--hypothesis", "h1"),
    "stop": ("--reason", LONG_REASON),
    "run": (),
    "reconcile": (),
    "kill": ("--reason", LONG_REASON),
    "resume": ("--reason", LONG_REASON),
    "abandon": ("--reason", LONG_REASON),
    "override": ("--kind", "engage_kill_switch", "--reason", LONG_REASON),
    "settle": ("--order", "tp-a", "--reason", LONG_REASON),
}


class _BookFactory(_Factory):
    """One scripted fake per book, each on its own account (`PA1` for `main`,
    `P<book>` otherwise), so a second book can start flat on its own account."""

    def __init__(self, clock: _Clock) -> None:
        super().__init__(clock)
        self.fakes: dict[str, FakeBroker] = {"main": self.fake}

    def __call__(self, _settings: Settings, clock: Any, book_id: str) -> FakeBroker:
        self.clocks.append(clock)
        self.books.append(book_id)
        if book_id not in self.fakes:
            self.fakes[book_id] = FakeBroker(
                assets=FakeBroker.active_assets("SPY"),
                clock=clock,
                price_of=lambda _s: 100.0,
                auto_fill=False,
                account_id=f"P{book_id}",
            )
        return self.fakes[book_id]


@pytest.fixture
def books(tmp_path: Path, clock: _Clock) -> _BookFactory:
    """Windows open in books `main` and `zeta`, each started by `paper start`."""
    factory = _BookFactory(clock)
    _register_h1(tmp_path, signed_off=True)
    for book in ("zeta", "main"):
        out = _paper(clock, factory, "start", "--hypothesis", "h1", "--book", book)
        assert out.exit_code == 0, out.output
    factory.books.clear()
    return factory


@pytest.mark.parametrize("command", sorted(BOOK_COMMANDS))
@pytest.mark.parametrize("token", ["../x", "a.b", "", "main\n"])
def test_a_book_outside_the_token_grammar_is_a_usage_error_before_any_broker(
    command: str, token: str, clock: _Clock, factory: _Factory
) -> None:
    store = Path(_settings().store.path)
    before = _sha256(store)
    out = _paper(clock, factory, command, *BOOK_COMMANDS[command], "--book", token)
    assert out.exit_code == 2, out.output
    assert "--book: book_id must match ^[A-Za-z0-9]+$" in out.output
    assert factory.clocks == []
    assert _sha256(store) == before
    assert list(store.parent.glob("*.lock")) == []


def test_book_is_a_plain_option_never_read_from_the_environment() -> None:
    group: Any = typer.main.get_command(cli.make_app())
    for name in BOOK_COMMANDS:
        (param,) = [p for p in group.commands["paper"].commands[name].params if "--book" in p.opts]
        assert param.opts == ["--book"], name
        assert param.default is None, name
        assert param.envvar is None, name
        assert param.allow_from_autoenv is False, name


def test_the_default_broker_is_the_paper_factory_for_every_book() -> None:
    """No flag selects an endpoint: `--book` reaches only `build_broker`'s book,
    which picks a paper key pair (ADR 0017 B.2)."""
    default = inspect.signature(cli.make_app).parameters["broker"].default
    assert default is build_broker
    assert list(inspect.signature(build_broker).parameters) == ["settings", "clock", "book_id"]


@pytest.mark.parametrize(
    ("command", "builds"),
    [
        ("stop", True),
        ("reconcile", True),
        ("resume", True),
        ("abandon", True),
        ("kill", False),
        ("override", False),
    ],
)
def test_book_selects_the_books_window_and_its_broker(
    command: str, builds: bool, clock: _Clock, books: _BookFactory
) -> None:
    main_calls = books.fakes["main"].calls
    out = _paper(clock, books, command, *BOOK_COMMANDS[command], "--book", "zeta")
    assert out.exit_code == 0, out.output
    assert books.books == (["zeta"] if builds else [])
    assert books.fakes["main"].calls == main_calls  # main's account is never read
    with duckdb.connect(_settings().store.path, read_only=True) as conn:
        zeta = conn.execute("SELECT window_id FROM paper_windows WHERE book_id = 'zeta'").fetchone()
        main = conn.execute("SELECT window_id FROM paper_windows WHERE book_id = 'main'").fetchone()
        touched = {
            r[0]
            for r in conn.execute(
                "SELECT window_id FROM kill_switch UNION ALL SELECT window_id FROM overrides "
                "UNION ALL SELECT window_id FROM paper_window_stops "
                "UNION ALL SELECT window_id FROM reconciliations"
            ).fetchall()
        }
    assert zeta is not None and main is not None
    assert touched <= {zeta[0]}, (command, touched)


def test_start_with_book_opens_the_window_in_that_book_on_its_broker(
    books: _BookFactory,
) -> None:
    with duckdb.connect(_settings().store.path, read_only=True) as conn:
        rows = conn.execute(
            "SELECT window_id, book_id, account_id FROM paper_windows ORDER BY window_id"
        ).fetchall()
    assert rows == [(1, "zeta", "Pzeta"), (2, "main", "PA1")]


def test_a_command_with_no_book_acts_on_paper_book_id_only(
    clock: _Clock, books: _BookFactory
) -> None:
    zeta_calls = books.fakes["zeta"].calls
    out = _paper(clock, books, "reconcile")
    assert out.exit_code == 0, out.output
    assert books.books == ["main"]
    assert books.fakes["zeta"].calls == zeta_calls
    assert "zeta" not in books.books


def test_paper_run_with_no_book_runs_every_open_book_in_token_order(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, books: _BookFactory
) -> None:
    order: list[str | None] = []
    real = paper_run.tracking_run

    def recording(*args: Any, **kwargs: Any) -> paper_run.RunOutcome:
        order.append(kwargs.get("book_id"))
        return real(*args, **kwargs)

    monkeypatch.setattr(paper_run, "tracking_run", recording)
    clock.now = SATURDAY
    out = _paper(clock, books, "run")
    assert out.exit_code == 0, out.output
    assert order == books.books == ["main", "zeta"]
    assert "paper run: book main: no_session" in out.output
    assert "paper run: book zeta: no_session" in out.output
    with duckdb.connect(_settings().store.path, read_only=True) as conn:
        rows = conn.execute(
            "SELECT w.book_id, s.status FROM paper_runs r JOIN paper_windows w USING (window_id) "
            "JOIN paper_run_results s USING (run_id) ORDER BY r.run_id"
        ).fetchall()
    assert rows == [("main", "no_session"), ("zeta", "no_session")]


def test_paper_run_with_book_runs_that_book_alone(clock: _Clock, books: _BookFactory) -> None:
    clock.now = SATURDAY
    out = _paper(clock, books, "run", "--book", "zeta")
    assert out.exit_code == 0, out.output
    assert books.books == ["zeta"]
    assert "paper run: no_session" in out.output
    assert _count("paper_runs") == 1


def test_a_crash_in_one_book_does_not_stop_the_next_and_exits_non_zero_scrubbed(
    clock: _Clock, books: _BookFactory
) -> None:
    def broken_main(settings: Settings, at: Any, book_id: str) -> FakeBroker:
        if book_id == "main":
            raise RuntimeError(f"no paper client for key {ALPACA_KEY} / {ALPACA_SECRET}")
        return books(settings, at, book_id)

    clock.now = SATURDAY
    result = CliRunner().invoke(cli.make_app(clock=clock, broker=broken_main), ["paper", "run"])
    assert result.exit_code == 1, result.output
    assert "paper run: book main: failed: RuntimeError" in result.output
    assert "Next: read ~/Library/Logs/tradepartner/paper.err.log" in result.output
    assert "paper run: book zeta: no_session" in result.output
    assert scrub_text(result.output, secrets=[ALPACA_KEY, ALPACA_SECRET])[1] == 0
    assert books.books == ["zeta"]


def test_a_write_failed_exit_in_any_book_is_the_drivers_exit(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, books: _BookFactory
) -> None:
    real = paper_run.tracking_run

    def halted(*args: Any, **kwargs: Any) -> paper_run.RunOutcome:
        if kwargs["book_id"] == "main":
            raise SystemExit(WRITE_FAILED_EXIT_CODE)
        return real(*args, **kwargs)

    monkeypatch.setattr(paper_run, "tracking_run", halted)
    clock.now = SATURDAY
    out = _paper(clock, books, "run")
    assert out.exit_code == WRITE_FAILED_EXIT_CODE
    assert "paper run: book main: exited 3" in out.output
    assert "paper run: book zeta: no_session" in out.output


def test_a_single_book_other_than_paper_book_id_is_named_on_its_line(
    clock: _Clock, books: _BookFactory
) -> None:
    assert _paper(clock, books, "stop", "--reason", LONG_REASON).exit_code == 0
    assert _paper(clock, books, "abandon", "--reason", LONG_REASON).exit_code == 0
    books.books.clear()
    clock.now = SATURDAY
    out = _paper(clock, books, "run")
    assert out.exit_code == 0, out.output
    assert books.books == ["zeta"]
    assert "paper run: book zeta: no_session" in out.output


def test_a_run_exiting_with_a_message_keeps_it_on_its_line(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, books: _BookFactory
) -> None:
    real = paper_run.tracking_run

    def exiting(*args: Any, **kwargs: Any) -> paper_run.RunOutcome:
        if kwargs["book_id"] == "main":
            raise SystemExit("the halt path could not finish")
        return real(*args, **kwargs)

    monkeypatch.setattr(paper_run, "tracking_run", exiting)
    clock.now = SATURDAY
    out = _paper(clock, books, "run")
    assert out.exit_code == 1
    assert "paper run: book main: exited 1: the halt path could not finish" in out.output


def test_paper_kill_all_engages_every_open_book(clock: _Clock, books: _BookFactory) -> None:
    out = _paper(clock, books, "kill", "--all", "--reason", LONG_REASON)
    assert out.exit_code == 0, out.output
    assert "paper kill: book main: engaged" in out.output
    assert "paper kill: book zeta: engaged" in out.output
    with duckdb.connect(_settings().store.path, read_only=True) as conn:
        rows = conn.execute(
            "SELECT w.book_id FROM kill_switch k JOIN paper_windows w USING (window_id) "
            "WHERE k.state = 'engaged' ORDER BY k.event_id"
        ).fetchall()
    assert rows == [("main",), ("zeta",)]
    assert books.books == []  # kill builds no broker


@pytest.mark.usefixtures("books")
def test_paper_kill_all_tries_every_book_after_one_fails(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, books: _BookFactory
) -> None:
    real = window.kill

    def failing(*args: Any, book_id: str | None = None, **kwargs: Any) -> int:
        if book_id == "main":
            raise window.KillWriteFailed("store gone")
        return real(*args, book_id=book_id, **kwargs)

    monkeypatch.setattr(window, "kill", failing)
    out = _paper(clock, books, "kill", "--all", "--reason", LONG_REASON)
    assert out.exit_code == WRITE_FAILED_EXIT_CODE
    assert "paper kill: book main: NOT engaged" in out.output
    assert "paper kill: book zeta: engaged" in out.output


def test_paper_kill_all_with_book_is_a_usage_error(clock: _Clock, factory: _Factory) -> None:
    out = _paper(clock, factory, "kill", "--all", "--book", "main", "--reason", LONG_REASON)
    assert out.exit_code == 2
    assert "--all and --book" in out.output


def test_paper_kill_all_with_no_open_book_exits_no_window(clock: _Clock, factory: _Factory) -> None:
    _register_h1(Path(), signed_off=False)  # a store with a journal, no window
    out = _paper(clock, factory, "kill", "--all", "--reason", LONG_REASON)
    assert out.exit_code == NO_WINDOW, out.output
    assert "no_window" in out.output


def test_paper_kill_all_with_missing_store_refuses_without_writing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: _Clock, factory: _Factory
) -> None:
    missing_dir = tmp_path / "missing-store"
    monkeypatch.setenv("STORE__PATH", str(missing_dir / "paper.duckdb"))

    single = _paper(clock, factory, "kill", "--reason", LONG_REASON)
    all_books = _paper(clock, factory, "kill", "--all", "--reason", LONG_REASON)

    assert single.exit_code == NO_WINDOW, single.output
    assert all_books.exit_code == single.exit_code
    assert all_books.output == single.output
    assert str(missing_dir / "paper.duckdb") in single.output
    assert "kill switch NOT engaged" in single.output
    assert not missing_dir.exists()
    assert factory.books == []


# --- `paper settle` (plan T84c; spec req 17, #571) ---------------------------------------
#
# The orders are journaled on window 1 (opened by `paper start`) the way a run
# writes them, the fake submits the acknowledged ones, and `paper kill` engages
# the switch the settlement needs.

#: The broker reads `paper settle` may make; never `submit` or `cancel`.
SETTLE_READS = {"account", "get_order", "open_orders", "fills", "positions"}
PLACED_AT = SESSION_CLOCK + timedelta(minutes=1)
SETTLE_CLOCK = SESSION_CLOCK + timedelta(minutes=5)


def _place(fake: FakeBroker, coid: str, *, acknowledged: bool = True) -> None:
    """A run, its decision, the order and its `pending` event on window 1;
    when `acknowledged`, the fake's submit (it stays accepted) and the
    `accepted` event with the broker's id."""
    with open_for_write(_settings()) as conn:
        run_id = journal.append(
            conn,
            PaperRunRow(
                window_id=1,
                session=PLACED_AT.date(),
                kind="rebalance",
                started_at=PLACED_AT,
                invoked_by="scheduler",
                code_version="test",
                known_at=PLACED_AT,
                ingested_at=PLACED_AT,
            ),
        )
        assert run_id is not None
        journal.append(
            conn,
            PaperRunResultRow(
                run_id=run_id,
                finished_at=PLACED_AT,
                status="ok",
                clock_fault=False,
                known_at=PLACED_AT,
                ingested_at=PLACED_AT,
            ),
        )
        decision_id = journal.append(
            conn,
            DecisionRow(
                run_id=run_id,
                rebalance_session=HOLDOUT_END,
                security_id="SEC_SPY",
                side="buy",
                planned_quantity=10.0,
                whole_share=False,
                decision="trade",
                reason=None,
                known_at=PLACED_AT,
                ingested_at=PLACED_AT,
            ),
        )
        assert decision_id is not None
        journal.append(
            conn,
            OrderRow(
                client_order_id=coid,
                decision_id=decision_id,
                run_id=run_id,
                session=PLACED_AT.date(),
                attempt=1,
                phase="buy",
                security_id="SEC_SPY",
                symbol="SPY",
                side="buy",
                quantity=10.0,
                sells_in_flight_at_submit=False,
                known_at=PLACED_AT,
                ingested_at=PLACED_AT,
            ),
        )
        journal.append(
            conn,
            OrderEventRow(
                client_order_id=coid, status="pending", known_at=PLACED_AT, ingested_at=PLACED_AT
            ),
        )
        if acknowledged:
            placed = fake.submit(OrderRequest(coid, "SPY", Side.BUY, quantity=10.0))
            journal.append(
                conn,
                OrderEventRow(
                    client_order_id=coid,
                    status="accepted",
                    broker_order_id=placed.broker_order_id,
                    known_at=PLACED_AT,
                    ingested_at=PLACED_AT,
                ),
            )


def _engage(clock: _Clock, factory: _Factory) -> None:
    clock.now = SETTLE_CLOCK
    assert _paper(clock, factory, "kill", "--reason", LONG_REASON).exit_code == 0


def _settle(clock: _Clock, factory: _Factory, *args: str) -> Out:
    clock.step = timedelta(microseconds=1)
    return _paper(clock, factory, "settle", *args)


@pytest.mark.parametrize(
    ("args", "says"),
    [
        (("--reason", LONG_REASON), "Missing option '--order'"),
        (("--order", "tp-a"), "Missing option '--reason'"),
        (
            ("--order", "tp-a", "--order", "tp-b", "--reason", LONG_REASON),
            "--order is given exactly once",
        ),
        (("--order", "tp-a", "--reason", "   "), "--reason must be non-blank"),
        (("--order", "  ", "--reason", LONG_REASON), "--order must be non-blank"),
    ],
)
def test_settle_without_one_order_and_a_reason_is_a_usage_error_before_any_broker(
    args: tuple[str, ...], says: str, clock: _Clock, factory: _Factory
) -> None:
    out = _settle(clock, factory, *args)
    assert out.exit_code == cli.USAGE_ERROR, out.output
    assert says in re.sub(r"\x1b\[[0-9;]*m", "", out.output)  # rich colours it in CI
    assert factory.clocks == []


def test_settle_with_no_window_exits_no_window(clock: _Clock, factory: _Factory) -> None:
    out = _settle(clock, factory, "--order", "tp-a", "--reason", LONG_REASON)
    assert out.exit_code == NO_WINDOW, out.output
    assert "refused: no_window" in out.output
    assert factory.fake.calls == ()


def _vanished(fake: FakeBroker) -> None:
    _place(fake, "tp-a")
    fake.apply("tp-a", Vanish())


def _expired_with_position(fake: FakeBroker) -> None:
    _place(fake, "tp-a")
    fake.apply("tp-a", Expire())
    fake.apply_account(SetPosition("SPY", 0.5))


def _unjournaled_fill(fake: FakeBroker) -> None:
    _place(fake, "tp-a")
    fake.apply("tp-a", PartialFill(4, 100.0))
    fake.apply("tp-a", Expire())
    fake.apply_account(SetPosition("SPY", None))


def _other_open_order(fake: FakeBroker) -> None:
    _place(fake, "tp-a")
    _place(fake, "tp-b")
    fake.apply("tp-a", Expire())


def _terminal(fake: FakeBroker) -> None:
    _place(fake, "tp-a")
    with open_for_write(_settings()) as conn:
        journal.append(
            conn,
            OrderEventRow(
                client_order_id="tp-a",
                status="expired",
                known_at=PLACED_AT,
                ingested_at=PLACED_AT,
            ),
        )


#: Each refusal of `window.settle_order`, the state that makes it, whether the
#: switch is engaged, and the reason; every one exits `refused`.
SETTLE_REFUSALS: list[tuple[str, Callable[[FakeBroker], None], bool, str, str]] = [
    ("unknown_order", lambda fake: None, True, LONG_REASON, "tp-none"),
    ("already_terminal", _terminal, True, LONG_REASON, "tp-a"),
    (
        "pending_order",
        lambda fake: _place(fake, "tp-a", acknowledged=False),
        True,
        LONG_REASON,
        "tp-a",
    ),
    ("reason", lambda fake: _place(fake, "tp-a"), True, "short", "tp-a"),
    ("not_engaged", lambda fake: _place(fake, "tp-a"), False, LONG_REASON, "tp-a"),
    ("broker_open", lambda fake: _place(fake, "tp-a"), True, LONG_REASON, "tp-a"),
    ("unjournaled_fill", _unjournaled_fill, True, LONG_REASON, "tp-a"),
    ("unexplained_position", _expired_with_position, True, LONG_REASON, "tp-a"),
    ("other_open_order", _other_open_order, True, LONG_REASON, "tp-a"),
]


@pytest.mark.usefixtures("started")
@pytest.mark.parametrize(
    ("code", "arrange", "engaged", "reason", "coid"),
    SETTLE_REFUSALS,
    ids=[r[0] for r in SETTLE_REFUSALS],
)
def test_each_settle_refusal_exits_refused_and_writes_nothing(
    clock: _Clock,
    factory: _Factory,
    code: str,
    arrange: Callable[[FakeBroker], None],
    engaged: bool,
    reason: str,
    coid: str,
) -> None:
    arrange(factory.fake)
    if engaged:
        _engage(clock, factory)
    else:
        clock.now = SETTLE_CLOCK
    mark = len(factory.fake.calls)
    out = _settle(clock, factory, "--order", coid, "--reason", reason)
    assert out.exit_code == REFUSED, out.output
    assert f"refused: {code}:" in out.output
    assert _count("overrides") == 0
    assert {c.method for c in factory.fake.calls[mark:]} <= SETTLE_READS


@pytest.mark.usefixtures("started")
def test_settle_on_another_account_exits_refused(clock: _Clock, factory: _Factory) -> None:
    _place(factory.fake, "tp-a")
    factory.fake.apply("tp-a", Vanish())
    _engage(clock, factory)
    factory.fake = FakeBroker(
        assets=FakeBroker.active_assets("SPY"),
        clock=clock,
        price_of=lambda _s: 100.0,
        auto_fill=False,
        account_id="PA2",
    )
    out = _settle(clock, factory, "--order", "tp-a", "--reason", LONG_REASON)
    assert out.exit_code == REFUSED, out.output
    assert "refused: account_mismatch:" in out.output
    assert _count("overrides") == 0


@pytest.mark.usefixtures("started")
def test_settle_under_a_held_run_lock_exits_locked(clock: _Clock, factory: _Factory) -> None:
    _vanished(factory.fake)
    _engage(clock, factory)
    before = factory.fake.calls
    with run_lock(_settings()):
        out = _settle(clock, factory, "--order", "tp-a", "--reason", LONG_REASON)
    assert out.exit_code == cli.PAPER_REFUSAL_EXIT["locked"], out.output
    assert "refused: locked" in out.output
    assert factory.fake.calls == before
    assert _count("overrides") == 0


@pytest.mark.usefixtures("started")
def test_settle_journals_an_order_the_broker_forgot(clock: _Clock, factory: _Factory) -> None:
    _vanished(factory.fake)
    _engage(clock, factory)
    factory.clocks.clear()
    mark = len(factory.fake.calls)
    out = _settle(clock, factory, "--order", "tp-a", "--reason", LONG_REASON)
    assert out.exit_code == 0, out.output
    assert "paper settle: tp-a settled (override 1" in out.output
    assert "reset" in out.output
    assert {c.method for c in factory.fake.calls[mark:]} <= SETTLE_READS
    assert factory.clocks == [clock]
    with duckdb.connect(_settings().store.path, read_only=True) as conn:
        assert conn.execute("SELECT kind, client_order_id FROM overrides").fetchall() == [
            ("settle_order", "tp-a")
        ]
        assert conn.execute(
            "SELECT status, reason FROM order_events WHERE client_order_id = 'tp-a' "
            "AND reason = 'owner_settled_unknown'"
        ).fetchall() == [("cancelled", "owner_settled_unknown")]


@pytest.mark.usefixtures("started")
def test_settle_journals_an_order_the_broker_reports_finished(
    clock: _Clock, factory: _Factory
) -> None:
    """Not the reset case: the broker knows the order expired, holds nothing."""
    _place(factory.fake, "tp-a")
    factory.fake.apply("tp-a", Expire())
    _engage(clock, factory)
    mark = len(factory.fake.calls)
    out = _settle(clock, factory, "--order", "tp-a", "--reason", LONG_REASON)
    assert out.exit_code == 0, out.output
    assert "paper settle: tp-a settled (override 1" in out.output
    assert "reset" not in out.output
    assert {c.method for c in factory.fake.calls[mark:]} <= SETTLE_READS
    assert _count("overrides") == 1


@pytest.mark.usefixtures("started")
def test_settle_hands_the_writer_the_built_broker_and_the_one_clock(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    seen: list[tuple[Any, ...]] = []
    books: list[Any] = []

    def recording(*args: Any, book_id: Any = None) -> window.SettleResult:
        seen.append(args)
        books.append(book_id)
        return window.SettleResult(7, args[4], SETTLE_CLOCK, reset=False)

    monkeypatch.setattr(window, "settle_order", recording)
    factory.clocks.clear()
    factory.books.clear()
    out = _settle(clock, factory, "--order", "tp-a", "--reason", LONG_REASON)
    assert out.exit_code == 0, out.output
    ((settings, _connect, broker, settle_clock, coid, reason),) = seen
    assert broker is factory.fake
    assert books == factory.books == ["main"]
    assert settle_clock is clock is factory.clocks[0]
    assert (coid, reason) == ("tp-a", LONG_REASON)
    assert settings.store.path == _settings().store.path


def test_settle_order_is_never_read_from_an_auto_envvar() -> None:
    group: Any = typer.main.get_command(cli.make_app())
    settle = group.commands["paper"].commands["settle"]
    (param,) = [p for p in settle.params if "--order" in p.opts]
    assert param.envvar is None
    assert param.allow_from_autoenv is False


# --- `--book` on status, report and check (ADR 0017 B.7; plan T156) ---------------

#: `paper status` and `paper check` on the `started` window exactly as they printed
#: before books existed (captured on main before T156): with one book, `main`, and
#: `month_end`, H1's output must not change by a byte.
STATUS_MAIN = (
    "window 1 (first rebalance 2026-10-30)\n"
    "as of 2026-10-01 10:00 ET (14:00 UTC); last updated n/a; STALE: no run for S-1\n"
    "positions 0 (value 0.00); open orders 0; targets 0\n"
    "kill switch released (causes: -)\n"
    "reconciliation n/a\n"
    "slippage vs open (bp, adverse positive, per order): buy n=0; sell n=0; all n=0; "
    "no bar 0; off session 0; pending 0\n"
    "slippage split at arrival (bp, open->arrival + arrival->fill = total, per order "
    "with an arrival price): buy n=0; sell n=0; all n=0; no arrival price 0\n"
    "no successful EDGAR ingest yet; run `tradepartner ingest`\n"
    "alerts (0):\n"
    "exam: tracking window; machine pass, edge unjudged\n"
    "exam budget 0 of 4 (ledger), 0 exam windows in the store\n"
)
CHECK_MAIN = (
    "FAIL rebalance_count: 0 of 6 rebalance sessions done so far, about 6 months to go\n"
    "FAIL tracking: no paper_reports row yet\n"
    "PASS chain: no incomplete chain once due\n"
    "PASS override_reason: every override reason meets the frozen minimum\n"
)
CHECK_MAIN_VERBOSE = (
    "FAIL rebalance_count: 0 scheduler-executed rebalance session(s) [], need >= 6 "
    "(query: distinct rebalance_events.rebalance_session with status='executed' whose "
    "writing paper_runs row has invoked_by='scheduler')\n"
    "FAIL tracking: no paper_reports row yet (query: req 10 tracking check "
    "(report.compare_months) over the window's latest paper_reports row's trial)\n"
    "PASS chain: no incomplete chain once due (query: every order's chain (order -> "
    "terminal event -> outcome) once its outcome is due (spec req 8), and no live fill "
    "journaled after its order's terminal event (req 17))\n"
    "PASS override_reason: every override reason meets the frozen minimum (query: "
    "overrides.reason, trimmed, against the frozen paper.min_override_reason_chars)\n"
)


def _open_book_b() -> int:
    """A second book's window beside `started`'s, on its own account."""
    with open_for_write(_settings()) as conn:
        main = journal.latest_window(conn, "main")
        assert main is not None
        window_id = journal.append(
            conn, replace(main, window_id=None, account_id="PB1", book_id="b")
        )
    assert window_id is not None
    return window_id


@pytest.mark.usefixtures("started")
@pytest.mark.parametrize("flags", [(), ("--book", "main")])
def test_status_and_check_for_main_are_byte_identical(
    flags: tuple[str, ...], clock: _Clock, factory: _Factory
) -> None:
    _open_book_b()  # a newer window of another book changes nothing for `main`
    status = _paper(clock, factory, "status", *flags)
    check = _paper(clock, factory, "check", *flags)
    assert (status.exit_code, status.output) == (0, STATUS_MAIN)
    assert (check.exit_code, check.output) == (1, CHECK_MAIN)
    verbose = _paper(clock, factory, "check", *flags, "--verbose")
    assert (verbose.exit_code, verbose.output) == (1, CHECK_MAIN_VERBOSE)


@pytest.mark.usefixtures("started")
def test_status_and_check_for_another_book_read_that_books_window(
    clock: _Clock, factory: _Factory
) -> None:
    missing = _paper(clock, factory, "status", "--book", "b")
    assert (missing.exit_code, missing.output) == (
        0,
        "paper status: no paper window yet for book 'b'\n",
    )
    no_window = _paper(clock, factory, "check", "--book", "b")
    assert no_window.exit_code == 1
    assert "no paper window" in no_window.output
    b_window = _open_book_b()
    status = _paper(clock, factory, "status", "--book", "b")
    assert status.exit_code == 0
    assert status.output.startswith(f"window {b_window} (first rebalance 2026-10-30)\n")


@pytest.mark.usefixtures("started")
def test_status_prints_alert_ids_for_each_book(clock: _Clock, factory: _Factory) -> None:
    _open_book_b()
    at = datetime(2026, 10, 30, 14, tzinfo=UTC)
    with open_for_write(_settings()) as conn:
        ids = {}
        for book in ("main", "b"):
            alert_id = journal.append(
                conn,
                journal.AlertRow(
                    book_id=book,
                    session=at.date(),
                    kind="locked",
                    message=f"{book} lock held",
                    at=at,
                    known_at=at,
                    ingested_at=at,
                ),
            )
            assert alert_id is not None
            ids[book] = alert_id
    for book in ("main", "b"):
        out = _paper(clock, factory, "status", "--book", book)
        assert out.exit_code == 0, out.output
        assert f"  #{ids[book]} {at} locked {at.date()}: {book} lock held\n" in out.output


@pytest.mark.usefixtures("started")
def test_status_all_prints_one_summary_line_per_book(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    b_window = _open_book_b()
    out = _paper(clock, factory, "status", "--all")
    assert out.exit_code == 0, out.output
    nxt = "next rebalance 2026-10-30 (data day; trades the next session)\n"
    assert out.output == (
        "b: trading, 0 issues\n"
        "main: trading, 0 issues\n"
        "waiting on you: nothing\n"
        "no successful EDGAR ingest yet; run `tradepartner ingest`\n"
        f"book b: window {b_window} open; positions 0; open orders 0; kill switch released; "
        f"last run n/a; {nxt}"
        f"book main: window 1 open; positions 0; open orders 0; kill switch released; "
        f"last run n/a; {nxt}"
        "book b; exam: tracking window; machine pass, edge unjudged\n"
        "book main; exam: tracking window; machine pass, edge unjudged\n"
        "exam budget 0 of 4 (ledger), 0 exam windows in the store\n"
    )


def _overdue_delisting_rows(*, paid: bool = False) -> None:
    """Window 1: ACA removed on 2026-10-01 with no cash; a reconciliation after the
    window recorded `overdue delisting cash` for it (#411); `paid` adds the late cash."""
    at = datetime(2026, 10, 9, 14, tzinfo=UTC)
    allowed = [{"reason": "overdue delisting cash", "difference": 3.356, "security_id": "ACA"}]
    with open_for_write(_settings()) as conn:
        journal.append(
            conn,
            journal.AdjustmentRow(
                window_id=1,
                session=date(2026, 10, 1),
                kind="corporate_action_cash",
                security_id="ACA",
                quantity=-3.356,
                cash=0.0,
                explanation_json=json.dumps({"explanation": "listing ended"}),
                known_at=at,
                ingested_at=at,
            ),
        )
        if paid:
            journal.append(
                conn,
                journal.AdjustmentRow(
                    window_id=1,
                    session=date(2026, 10, 10),
                    kind="corporate_action_cash",
                    security_id="ACA",
                    cash=100.0,
                    explanation_json=json.dumps({"delisting_cash": True}),
                    known_at=at,
                    ingested_at=at,
                ),
            )
        journal.append(
            conn,
            journal.ReconciliationRow(
                window_id=1,
                at=at,
                status="ok",
                broker_cash=1.0,
                mismatches_json=json.dumps({"mismatches": [], "allowed": allowed}),
                known_at=at,
                ingested_at=at,
            ),
        )


_OVERDUE_LINE = "ACA: delisting cash overdue since 2026-10-01 \u2014 check Alpaca's activity"


@pytest.mark.usefixtures("started")
def test_status_shows_a_delisting_whose_cash_is_overdue(clock: _Clock, factory: _Factory) -> None:
    _overdue_delisting_rows()
    out = _paper(clock, factory, "status")
    assert out.exit_code == 0, out.output
    assert f"\n{_OVERDUE_LINE}\n" in out.output
    all_books = _paper(clock, factory, "status", "--all")
    assert all_books.exit_code == 0, all_books.output
    assert f"book main; {_OVERDUE_LINE}\n" in all_books.output


@pytest.mark.usefixtures("started")
def test_status_drops_the_overdue_line_once_the_cash_is_booked(
    clock: _Clock, factory: _Factory
) -> None:
    _overdue_delisting_rows(paid=True)
    assert "delisting cash overdue" not in _paper(clock, factory, "status").output


def _edgar_run(finished: datetime, *, status: str = "ok", source: str = "edgar") -> None:
    """One daily ingest run row (#2197), written the way `ingest` records it."""
    with open_for_write(_settings()) as conn:
        conn.execute(
            "INSERT INTO ingestion_runs (run_id, started_at, finished_at, status, source, mode) "
            "VALUES (?, ?, ?, ?, ?, 'session')",
            [f"r-{source}-{status}-{finished.isoformat()}", finished, finished, status, source],
        )


_EDGAR_LINE_3 = (
    "EDGAR data 3 sessions old (last ok ingest covered 2026-09-25); "
    "check the ingest run (`tradepartner ingest`)"
)


@pytest.mark.usefixtures("started")
def test_status_stays_quiet_below_the_edgar_age_limit(
    clock: _Clock, factory: _Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _edgar_run(datetime(2026, 9, 28, 22, tzinfo=UTC))  # covers 09-28: 2 sessions by 10-01
    for args in (("status",), ("status", "--all")):
        out = _paper(clock, factory, *args)
        assert out.exit_code == 0, out.output
        assert "EDGAR data" not in out.output


@pytest.mark.usefixtures("started")
def test_status_shows_edgar_data_three_sessions_old(
    clock: _Clock, factory: _Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _edgar_run(datetime(2026, 9, 25, 22, tzinfo=UTC))  # covers 09-25: 3 sessions by 10-01
    out = _paper(clock, factory, "status")
    assert out.exit_code == 0, out.output
    assert f"\n{_EDGAR_LINE_3}" in out.output
    all_books = _paper(clock, factory, "status", "--all")
    assert all_books.exit_code == 0, all_books.output
    assert f"\n{_EDGAR_LINE_3}" in all_books.output
    assert "waiting on you: nothing" in all_books.output  # no new waiting kind


@pytest.mark.usefixtures("started")
def test_edgar_age_ignores_failed_and_other_source_runs_and_resets_on_an_ok_run(
    clock: _Clock, factory: _Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _edgar_run(datetime(2026, 9, 25, 22, tzinfo=UTC))
    _edgar_run(datetime(2026, 9, 30, 22, tzinfo=UTC), status="failed")
    _edgar_run(datetime(2026, 9, 30, 22, tzinfo=UTC), source="alpaca")
    assert _EDGAR_LINE_3 in _paper(clock, factory, "status").output
    _edgar_run(datetime(2026, 9, 30, 22, tzinfo=UTC))  # an ok run resets it
    assert "EDGAR data" not in _paper(clock, factory, "status").output


@pytest.mark.usefixtures("started")
def test_edgar_age_ignores_an_ok_run_finished_after_now(clock: _Clock, factory: _Factory) -> None:
    _edgar_run(datetime(2026, 9, 25, 22, tzinfo=UTC))
    _edgar_run(datetime(2026, 10, 1, 20, tzinfo=UTC))  # after SESSION_CLOCK: not yet known
    with duckdb.connect(_settings().store.path, read_only=True) as conn:
        age = ops.edgar_age(conn, _settings(), SESSION_CLOCK)
    assert age is not None
    assert age.sessions == 3


@pytest.mark.usefixtures("started")
def test_edgar_age_counts_sessions_not_weekdays_across_thanksgiving(
    clock: _Clock, factory: _Factory
) -> None:
    # 2026-11-26 is Thanksgiving: last ok covered Tue 11-24; by Mon 11-30 close the
    # sessions are Wed 11-25, Fri 11-27 (13:00 close), Mon 11-30 = 3, not 4 weekdays.
    _edgar_run(datetime(2026, 11, 24, 22, tzinfo=UTC))
    with duckdb.connect(_settings().store.path, read_only=True) as conn:
        age = ops.edgar_age(conn, _settings(), datetime(2026, 11, 30, 23, tzinfo=UTC))
    assert age is not None
    assert age.sessions == 3
    assert age.last_ok_session == date(2026, 11, 24)


@pytest.mark.usefixtures("started")
def test_status_names_no_edgar_ingest_without_an_ok_run(
    clock: _Clock, factory: _Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _edgar_run(datetime(2026, 9, 30, 22, tzinfo=UTC), status="failed")
    _edgar_run(datetime(2026, 9, 30, 22, tzinfo=UTC), source="alpaca")
    for args in (("status",), ("status", "--all")):
        out = _paper(clock, factory, *args)
        assert out.exit_code == 0, out.output
        assert "no successful EDGAR ingest yet" in out.output
    with duckdb.connect(_settings().store.path, read_only=True) as conn:
        age = ops.edgar_age(conn, _settings(), SESSION_CLOCK)
    assert age is not None
    assert age.last_ok_session is None


@pytest.mark.usefixtures("started")
def test_edgar_age_reads_without_writing(clock: _Clock, factory: _Factory) -> None:
    _edgar_run(datetime(2026, 9, 25, 22, tzinfo=UTC))
    before = _count("ingestion_runs")
    with duckdb.connect(_settings().store.path, read_only=True) as conn:
        age = ops.edgar_age(conn, _settings(), SESSION_CLOCK)
    assert age is not None
    assert age.sessions == 3
    assert age.last_ok_session == date(2026, 9, 25)
    assert _count("ingestion_runs") == before


@pytest.mark.usefixtures("started")
def test_status_all_shows_a_secret_in_the_kill_reason_scrubbed(
    clock: _Clock, factory: _Factory
) -> None:
    secret = "PKREALSECRETVALUE1234567890"  # gitleaks:allow
    with open_for_write(_settings()) as conn:
        journal.append(
            conn,
            journal.KillSwitchRow(
                window_id=1,
                at=SESSION_CLOCK,
                state="engaged",
                source="owner",
                reason=f"stop\n  key {secret}",
                known_at=SESSION_CLOCK,
                ingested_at=SESSION_CLOCK,
            ),
        )
    out = _paper(clock, factory, "status", "--all")
    assert out.exit_code == 0, out.output
    assert "reason given: stop key" in out.output
    assert secret not in out.output


@pytest.mark.usefixtures("started")
def test_status_all_reads_the_injected_clock_not_the_wall_clock(
    clock: _Clock, factory: _Factory
) -> None:
    """#2655: `paper status --all` names the next rebalance after the command's
    clock, here pinned in January 2027, whatever month the wall clock is in."""
    clock.now = datetime(2027, 1, 5, 15, tzinfo=UTC)
    out = _paper(clock, factory, "status", "--all")
    assert out.exit_code == 0, out.output
    assert "next rebalance 2027-01-29 (data day; trades the next session)" in out.output
    assert "next rebalance 2026-" not in out.output


@pytest.mark.usefixtures("started")
def test_status_all_lists_two_waiting_items_byte_for_byte(
    clock: _Clock, factory: _Factory, live: Path
) -> None:
    b_window = _open_book_b()
    with open_for_write(_settings()) as conn:
        for window_id in (1, b_window):
            journal.append(
                conn,
                journal.KillSwitchRow(
                    window_id=window_id,
                    at=SESSION_CLOCK,
                    state="engaged",
                    source="owner",
                    reason="test",
                    known_at=SESSION_CLOCK,
                    ingested_at=SESSION_CLOCK,
                ),
            )
    before = _sha256(live)
    nxt = "next rebalance 2026-10-30 (data day; trades the next session)\n"
    since_et = (
        f"{SESSION_CLOCK.astimezone(ZoneInfo('America/New_York')):%Y-%m-%d %H:%M} ET "
        f"({SESSION_CLOCK:%H:%M} UTC)"
    )
    out = _paper(clock, factory, "status", "--all")
    assert (out.exit_code, out.output) == (
        0,
        "b: halted today; run: tradepartner paper resume --book b "
        '--reason "<why>"\n'
        "main: halted today; run: tradepartner paper resume --book main "
        '--reason "<why>"\n'
        "waiting on you (2):\n"
        f"  book b; kill_switch_engaged: kill switch engaged: you switched it on "
        f"(paper kill, or an override you set) (event 2); reason given: test; "
        f"since {since_et}; "
        f"command tradepartner paper resume --book b "
        '--reason "<why>"\n'
        f"  book main; kill_switch_engaged: kill switch engaged: you switched it on "
        f"(paper kill, or an override you set) (event 1); reason given: test; "
        f"since {since_et}; "
        f"command tradepartner paper resume --book main "
        '--reason "<why>"\n'
        "no successful EDGAR ingest yet; run `tradepartner ingest`\n"
        f"book b: window {b_window} open; positions 0; open orders 0; kill switch engaged; "
        f"last run n/a; {nxt}"
        f"book main: window 1 open; positions 0; open orders 0; kill switch engaged; "
        f"last run n/a; {nxt}"
        "book b; exam: tracking window; machine pass, edge unjudged\n"
        "book main; exam: tracking window; machine pass, edge unjudged\n"
        "exam budget 0 of 4 (ledger), 0 exam windows in the store\n",
    )
    assert _sha256(live) == before


@pytest.mark.usefixtures("started")
@pytest.mark.parametrize(
    ("cadence", "rebalance_day", "fill_day", "next_day", "has_orders"),
    [
        ("month_end", date(2026, 10, 30), date(2026, 11, 2), date(2026, 11, 30), True),
        ("week_end", date(2026, 10, 30), date(2026, 11, 2), date(2026, 11, 6), True),
        ("daily", date(2026, 10, 29), date(2026, 10, 30), date(2026, 10, 30), True),
        ("daily", date(2026, 10, 29), date(2026, 10, 30), date(2026, 10, 30), False),
    ],
)
def test_status_summary_labels_completed_rebalance_and_fill_lag(
    monkeypatch: pytest.MonkeyPatch,
    clock: _Clock,
    factory: _Factory,
    cadence: str,
    rebalance_day: date,
    fill_day: date,
    next_day: date,
    has_orders: bool,
) -> None:
    """A fill-session run names its own rebalance and whether it placed orders."""
    run_at = datetime.combine(fill_day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=14)
    clock.now = run_at
    with open_for_write(_settings()) as conn:
        window = journal.latest_window(conn, "main")
        assert window is not None and window.window_id is not None
        params = conn.execute(
            "SELECT params_json FROM hypotheses WHERE hypothesis_id = ?",
            [window.hypothesis_id],
        ).fetchone()
        assert params is not None
        updated = json.loads(params[0])
        updated["schedule.rebalance_cadence"] = cadence
        conn.execute(
            "UPDATE hypotheses SET params_json = ? WHERE hypothesis_id = ?",
            [json.dumps(updated), window.hypothesis_id],
        )
        conn.execute(
            "UPDATE paper_windows SET first_rebalance_session = ? WHERE window_id = ?",
            [rebalance_day, window.window_id],
        )
        run_id = journal.append(
            conn,
            journal.PaperRunRow(
                window_id=window.window_id,
                session=fill_day,
                kind="rebalance",
                started_at=run_at,
                invoked_by="scheduler",
                code_version="test",
                known_at=run_at,
                ingested_at=run_at,
            ),
        )
        assert run_id is not None
        journal.append(
            conn,
            journal.PaperRunResultRow(
                run_id=run_id,
                finished_at=run_at,
                status="ok",
                clock_fault=False,
                known_at=run_at,
                ingested_at=run_at,
            ),
        )
        decision_id = journal.append(
            conn,
            DecisionRow(
                run_id=run_id,
                rebalance_session=rebalance_day,
                security_id="0002023554",
                side="buy",
                whole_share=False,
                decision="trade",
                known_at=run_at,
                ingested_at=run_at,
            ),
        )
        assert decision_id is not None
        if has_orders:
            journal.append(
                conn,
                OrderRow(
                    client_order_id="tp-main-20261030-0002023554-buy-1",
                    decision_id=decision_id,
                    run_id=run_id,
                    session=fill_day,
                    attempt=1,
                    phase="buy",
                    security_id="0002023554",
                    symbol="AAPL",
                    side="buy",
                    notional=494.0,
                    sells_in_flight_at_submit=False,
                    known_at=run_at,
                    ingested_at=run_at,
                ),
            )
    out = _paper(clock, factory, "status", "--all")
    assert f"next rebalance {next_day} (data day; trades the next session)" in out.output
    expected = "traded today" if has_orders else "ran today with no orders"
    assert f"rebalance {rebalance_day} {expected}" in out.output
    assert f"next rebalance {next_day} (today (done))" not in out.output
    note = "Orders were sent; fills or rejections are recorded at the next scheduled run (08:05 ET)"
    assert (note in out.output) == has_orders
    detail = _paper(clock, factory, "status")
    assert (note in detail.output) == has_orders


def test_status_all_with_no_window(clock: _Clock, factory: _Factory) -> None:
    out = _paper(clock, factory, "status", "--all")
    assert (out.exit_code, out.output) == (
        0,
        "paper status: no paper window yet\n"
        "no successful EDGAR ingest yet; run `tradepartner ingest`\n"
        "waiting on you: nothing\n",
    )


def test_status_all_prints_the_shakedown_progress_after_the_queue(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    # #2298: progress is a line of its own, never an item under "waiting on you"
    progress = "shakedown in progress: E.1 sessions: 2 of 10 sessions"
    monkeypatch.setattr(
        ops,
        "owner_queue",
        lambda conn, s, now: ops.OwnerQueue(items=(), shakedown_progress=progress),
    )
    out = _paper(clock, factory, "status", "--all")
    assert out.exit_code == 0
    assert out.output.endswith(f"waiting on you: nothing\n{progress}\n")


@pytest.mark.parametrize(
    "args",
    [
        ("status", "--book", "b-1"),
        ("check", "--book", ""),
        ("report", "--book", "../x"),
        ("status", "--all", "--book", "main"),
    ],
)
def test_a_bad_book_or_all_with_book_is_a_usage_error(
    args: tuple[str, ...], clock: _Clock, factory: _Factory
) -> None:
    out = _paper(clock, factory, *args)
    assert out.exit_code == cli.USAGE_ERROR, out.output
    assert factory.clocks == []


def test_report_passes_the_book_and_prints_the_same_lines(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    """`paper report --book b` hands `b` to `report.report` (no flag hands None, so
    `paper.book_id`); the printed lines are the pre-T156 format, unchanged."""
    t0, t1 = date(2026, 10, 30), date(2026, 11, 30)
    canned = paper_report.Report(
        comparison=paper_report.PeriodComparison(
            tracking_rule="raw",
            tracking_k=2.0,
            periods=(
                paper_report.PeriodRow(
                    rebalance_session=t0,
                    next_session=t1,
                    raw=0.001,
                    dividend_term=0.0,
                    fill_timing_term=-0.0005,
                    residual=0.0005,
                    residue_term=0.0,
                    modelled_cost=0.002,
                    missed=False,
                    override=True,
                    skip_names=(),
                    excluded=False,
                    passed=True,
                ),
            ),
            passed=True,
            failing_period=None,
        ),
        targets=paper_report.TargetComparison(rows=()),
        paper_report=journal.PaperReportRow(
            window_id=1,
            trial_id=7,
            through_session=t1,
            run_at=SESSION_CLOCK,
            known_at=SESSION_CLOCK,
            ingested_at=SESSION_CLOCK,
        ),
    )
    books: list[str | None] = []

    def fake_report(_settings: Settings, _connect: Any, book_id: str | None = None) -> Any:
        books.append(book_id)
        return canned

    monkeypatch.setattr(paper_report, "report", fake_report)
    expected = (
        "paper report: trial 7 through 2026-11-30; rule raw, k 2; passed\n"
        "  2026-10-30: raw 0.001000 dividend 0.000000 fill -0.000500 residual 0.000500 "
        "residue 0.000000 cost 0.002000 override pass\n"
    )
    plain = _paper(clock, factory, "report")
    for_b = _paper(clock, factory, "report", "--book", "b")
    assert (plain.exit_code, plain.output) == (0, expected)
    assert (for_b.exit_code, for_b.output) == (0, expected)
    assert books == [None, "b"]
    flagged = replace(canned.comparison.periods[0], residue_untradable=("0001739445",))
    canned = replace(canned, comparison=replace(canned.comparison, periods=(flagged,)))
    flagged_out = _paper(clock, factory, "report")
    assert flagged_out.exit_code == 0
    assert "(residue untradable: 0001739445)" in flagged_out.output
    trued_up = replace(canned.comparison.periods[0], residue_trued_up=("0001739445",))
    canned = replace(canned, comparison=replace(canned.comparison, periods=(trued_up,)))
    trued_up_out = _paper(clock, factory, "report")
    assert trued_up_out.exit_code == 0
    assert "(residue trued up: 0001739445)" in trued_up_out.output


def test_report_prints_the_fidelity_line_after_the_unchanged_period_lines(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    """#3180: the report-only cumulative line and its excluded periods follow the
    period rows; the head and period lines are byte-identical to the format above."""
    t0, t1 = date(2026, 10, 30), date(2026, 11, 30)
    period = paper_report.PeriodRow(
        rebalance_session=t0,
        next_session=t1,
        raw=0.001,
        dividend_term=0.0,
        fill_timing_term=-0.0005,
        residual=0.0005,
        residue_term=0.0,
        modelled_cost=0.002,
        missed=True,
        override=False,
        skip_names=(),
        excluded=True,
        passed=True,
        paper_return=0.011,
        trial_return=0.010,
    )
    comparison = paper_report.PeriodComparison(
        tracking_rule="raw", tracking_k=2.0, periods=(period,), passed=True, failing_period=None
    )
    canned = paper_report.Report(
        comparison=comparison,
        targets=paper_report.TargetComparison(rows=()),
        paper_report=journal.PaperReportRow(
            window_id=1,
            trial_id=7,
            through_session=t1,
            run_at=SESSION_CLOCK,
            known_at=SESSION_CLOCK,
            ingested_at=SESSION_CLOCK,
        ),
        fidelity=paper_report.economic_fidelity(comparison, max_gap_bps=100.0, min_periods=6),
    )
    monkeypatch.setattr(paper_report, "report", lambda *_a, **_k: canned)
    out = _paper(clock, factory, "report")
    assert out.exit_code == 0, out.output
    assert out.output == (
        "paper report: trial 7 through 2026-11-30; rule raw, k 2; passed\n"
        "  2026-10-30: raw 0.001000 dividend 0.000000 fill -0.000500 residual 0.000500 "
        "residue 0.000000 cost 0.002000 excluded missed pass\n"
        "  fidelity (report only): cumulative paper 0.011000 trial 0.010000 gap +10.0 bp "
        "over 1 period(s); too few periods (max 100 bp, min 6 periods)\n"
        "  fidelity excluded periods, kept in the cumulative: 2026-10-30 (missed)\n"
    )


def test_short_report_prints_dividends_and_headline_fee(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    t0, t1 = date(2026, 10, 1), date(2026, 10, 2)
    period = paper_report.PeriodRow(
        rebalance_session=t0,
        next_session=t1,
        raw=0.0,
        dividend_term=-0.005,
        fill_timing_term=0.0,
        residual=-0.005,
        residue_term=0.0,
        modelled_cost=0.0,
        missed=False,
        override=False,
        skip_names=(),
        excluded=False,
        passed=True,
        short_dividend_term=0.005,
        short_borrow_fee_term=0.00001,
        short_book=True,
    )
    canned = paper_report.Report(
        comparison=paper_report.PeriodComparison(
            tracking_rule="raw",
            tracking_k=2.0,
            periods=(period,),
            passed=True,
            failing_period=None,
        ),
        targets=paper_report.TargetComparison(rows=()),
        paper_report=journal.PaperReportRow(
            window_id=1,
            trial_id=7,
            through_session=t1,
            run_at=SESSION_CLOCK,
            known_at=SESSION_CLOCK,
            ingested_at=SESSION_CLOCK,
        ),
    )
    monkeypatch.setattr(paper_report, "report", lambda *_a, **_k: canned)
    out = _paper(clock, factory, "report")
    assert out.exit_code == 0
    assert "short dividends 0.005000 headline borrow fee 0.000010\n" in out.output


@pytest.mark.usefixtures("started")
def test_short_status_prints_broker_and_ledger_values(
    clock: _Clock, factory: _Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.now = datetime(2026, 10, 2, 14, tzinfo=UTC)
    at = datetime(2026, 10, 1, 20, tzinfo=UTC)
    with open_for_write(_settings()) as conn:
        conn.execute(
            "UPDATE paper_windows SET frozen_json = ? WHERE window_id = 1",
            [json.dumps({"portfolio.side": "long_short"})],
        )
        run_id = journal.append(
            conn,
            journal.PaperRunRow(
                window_id=1,
                session=date(2026, 10, 1),
                kind="mark",
                started_at=at,
                invoked_by="tty",
                code_version="test",
                known_at=at,
                ingested_at=at,
            ),
        )
        assert run_id is not None
        journal.append(
            conn,
            journal.PositionDailyRow(
                run_id=run_id,
                session=date(2026, 10, 1),
                security_id="SEC_SPY",
                quantity=2.0,
                mark_price=50.0,
                value=100.0,
                cash=100_100.0,
                position_side="short",
                known_at=at,
                ingested_at=at,
            ),
        )
    original = factory.fake.account
    monkeypatch.setattr(
        factory.fake,
        "account",
        lambda: replace(original(), short_market_value=-103.0),
    )
    out = _paper(clock, factory, "status")
    assert out.exit_code == 0, out.output
    assert "short value: broker -103.00; ledger -100.00\n" in out.output


@pytest.mark.usefixtures("started")
def test_short_status_survives_broker_account_failure(
    clock: _Clock, factory: _Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    with open_for_write(_settings()) as conn:
        conn.execute(
            "UPDATE paper_windows SET frozen_json = ? WHERE window_id = 1",
            [json.dumps({"portfolio.side": "long_short"})],
        )

    def unavailable() -> Any:
        raise RuntimeError("account unavailable")

    monkeypatch.setattr(factory.fake, "account", unavailable)
    out = _paper(clock, factory, "status")
    assert out.exit_code == 0, out.output
    assert "short value: broker n/a; ledger 0.00\n" in out.output
    assert "kill switch released" in out.output


def test_report_with_nothing_to_compare_prints_a_plain_message_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    """#1923: fewer than two rebalances is not a failure; the owner reads one plain
    line (no traceback, no trial id) and the exit code is 0."""

    def fake_report(*_a: Any, **_k: Any) -> Any:
        raise paper_report.NothingToCompareYet(
            "paper report: nothing to compare yet; the first rebalance is 2026-10-30"
        )

    monkeypatch.setattr(paper_report, "report", fake_report)
    out = _paper(clock, factory, "report", "--book", "main")
    assert out.exit_code == 0
    assert out.output == (
        "paper report: nothing to compare yet; the first rebalance is 2026-10-30\n"
    )


def test_report_prints_slippage_na_when_the_line_could_not_be_computed(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    """#1741: a report whose slippage computation failed still prints the `n/a`
    line naming the reason; `report()` has already written the row."""
    canned = paper_report.Report(
        comparison=paper_report.PeriodComparison(
            tracking_rule="raw", tracking_k=2.0, periods=(), passed=True, failing_period=None
        ),
        targets=paper_report.TargetComparison(rows=()),
        paper_report=journal.PaperReportRow(
            window_id=1,
            trial_id=7,
            through_session=date(2026, 11, 30),
            run_at=SESSION_CLOCK,
            known_at=SESSION_CLOCK,
            ingested_at=SESSION_CLOCK,
        ),
        slippage=None,
        slippage_note="ValueError: not an XNYS session: 2019-08-31",
    )
    monkeypatch.setattr(paper_report, "report", lambda *_a, **_k: canned)
    out = _paper(clock, factory, "report")
    assert out.exit_code == 0
    assert out.output.splitlines()[-1] == (
        "slippage n/a (ValueError: not an XNYS session: 2019-08-31)"
    )


@pytest.mark.usefixtures("started")
def test_status_bounds_the_slippage_read_to_the_configured_sessions(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    """#1741: `paper status` hands `paper.status_slippage_sessions` to the slippage
    read, so the line never pays for the window's whole history."""
    seen: list[int | None] = []
    empty = paper_slippage.Slippage(
        buy=paper_slippage.SideSlippage(0, None, None, None),
        sell=paper_slippage.SideSlippage(0, None, None, None),
        overall=paper_slippage.SideSlippage(0, None, None, None),
        no_bar=0,
    )

    def recording(_conn: Any, _window_id: int, _now: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("sessions"))
        return empty

    monkeypatch.setattr(paper_slippage, "window_slippage", recording)
    out = _paper(clock, factory, "status")
    assert out.exit_code == 0, out.output
    assert seen == [_settings().paper.status_slippage_sessions]


def test_report_prints_the_slippage_line(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    """#1733: a report that carries a slippage summary prints its line, then its
    arrival split (#3179), last."""
    side = paper_slippage.SideSlippage(2, 15.0, 12.5, 20.0)
    canned = paper_report.Report(
        comparison=paper_report.PeriodComparison(
            tracking_rule="raw", tracking_k=2.0, periods=(), passed=True, failing_period=None
        ),
        targets=paper_report.TargetComparison(rows=()),
        paper_report=journal.PaperReportRow(
            window_id=1,
            trial_id=7,
            through_session=date(2026, 11, 30),
            run_at=SESSION_CLOCK,
            known_at=SESSION_CLOCK,
            ingested_at=SESSION_CLOCK,
        ),
        slippage=paper_slippage.Slippage(
            buy=side,
            sell=paper_slippage.SideSlippage(0, None, None, None),
            overall=side,
            no_bar=3,
            off_session=1,
            pending=2,
            buy_split=paper_slippage.ArrivalSplit(1, 10.0, 4.0, 6.0),
            overall_split=paper_slippage.ArrivalSplit(1, 10.0, 4.0, 6.0),
            no_arrival=1,
        ),
    )
    monkeypatch.setattr(paper_report, "report", lambda *_a, **_k: canned)
    out = _paper(clock, factory, "report")
    assert out.exit_code == 0
    assert out.output.splitlines()[-2:] == [
        "slippage vs open (bp, adverse positive, per order): "
        "buy n=2 wmean 15.00 median 12.50 p90 20.00; sell n=0; "
        "all n=2 wmean 15.00 median 12.50 p90 20.00; no bar 3; off session 1; pending 2",
        "slippage split at arrival (bp, open->arrival + arrival->fill = total, per order "
        "with an arrival price): buy n=1 +4.00 + +6.00 = +10.00; sell n=0; "
        "all n=1 +4.00 + +6.00 = +10.00; no arrival price 1",
    ]


# --- `paper shakedown` (ADR 0017 part E; plan T157b) --------------------------------


def _shakedown_line(name: str, passed: bool) -> paper_shakedown.ShakedownLine:
    return paper_shakedown.ShakedownLine(
        name=name, passed=passed, rows="r", query="q", thresholds="t", detail="d"
    )


def test_paper_shakedown_with_no_span_row_fails(clock: _Clock, factory: _Factory) -> None:
    out = _paper(clock, factory, "shakedown")
    assert out.exit_code == 1
    assert "no shakedown span is open yet" in out.output
    assert "decision shakedown-span" in out.output
    assert "failed" not in out.output and "ValueError" not in out.output
    old = _paper(clock, factory, "shakedown", "--verbose")
    assert old.exit_code == 1
    assert "failed: ValueError: no shakedown_span decision" in old.output
    assert factory.fake.calls == ()


def test_paper_shakedown_prints_seven_lines_and_fails_on_an_empty_journal(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    class _Healthy:
        ok = True
        failures: tuple[str, ...] = ()

    monkeypatch.setattr(paper_shakedown, "health_report", lambda conn, t, s: _Healthy())
    # the span is stamped by the registry's clock: freeze it before the CLI's clock (#3761)
    monkeypatch.setattr(registry, "utc_now", lambda: datetime(2026, 12, 1, 13, tzinfo=UTC))
    with open_for_write(_settings()) as conn:
        registry.record_decision(
            conn,
            kind=registry.SHAKEDOWN_SPAN_KIND,
            reason="H1 goes live first",
            values={"sessions": 10, "order_sessions": 5},
        )
    clock.now = datetime(2026, 12, 1, 14, tzinfo=UTC)
    out = _paper(clock, factory, "shakedown")
    assert out.exit_code == 1
    lines = out.output.strip().splitlines()
    assert len(lines) == 7
    assert lines[0].startswith("FAIL E.1 sessions:")
    assert "sessions >= 10, order sessions >= 5" not in lines[0]  # thresholds: --verbose
    assert "query:" not in lines[0]
    verbose = _paper(clock, factory, "shakedown", "--verbose")
    assert "sessions >= 10, order sessions >= 5" in verbose.output.splitlines()[0]
    assert "query:" in verbose.output.splitlines()[0]
    assert [line.split(":")[0].split(" ", 1)[1] for line in lines] == [
        "E.1 sessions",
        "E.2 reconciliation",
        "E.3 orders",
        "E.4 kill-switch drill",
        "E.5 journal",
        "E.6 alerts",
        "E.7 data",
    ]
    assert factory.fake.calls == ()


def test_paper_shakedown_exits_zero_when_every_line_passes_on_a_read_only_store(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    seen: list[datetime] = []

    def fake(
        conn: duckdb.DuckDBPyConnection, s: Settings, *, now: datetime
    ) -> paper_shakedown.Shakedown:
        seen.append(now)
        with pytest.raises(duckdb.Error):
            conn.execute("CREATE TABLE probe (x INTEGER)")
        lines = tuple(_shakedown_line(f"E.{i}", True) for i in range(1, 8))
        return paper_shakedown.Shakedown(span=None, lines=lines)  # type: ignore[arg-type]

    monkeypatch.setattr(paper_shakedown, "shakedown", fake)
    out = _paper(clock, factory, "shakedown")
    assert out.exit_code == 0, out.output
    assert out.output.count("PASS E.") == 7
    assert seen == [SESSION_CLOCK]


def test_status_all_on_an_outdated_journal_is_refused_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    def outdated(*_args: Any, **_kwargs: Any) -> Any:
        raise schema.SchemaVersionError("the journal predates schema version 17")

    monkeypatch.setattr(ops, "book_summaries", outdated)
    out = _paper(clock, factory, "status", "--all")
    assert out.exit_code == REFUSED
    assert out.output == "paper status: the journal predates schema version 17\n"


def test_book_reads_that_books_set_while_the_default_reads_main(
    export_file: Path, live: Path
) -> None:
    from dataclasses import replace

    _seed(live)
    later = SET_STAMP + timedelta(days=1)
    with open_for_write(_settings()) as conn:
        journal.append(
            conn, replace(_window(None, WINDOW_START + timedelta(days=1)), book_id="daily")
        )
        journal.append(
            conn,
            replace(
                _lot(3, date(2026, 3, 3), 5.0, 500.0),
                book_id="daily",
                known_at=later,
                ingested_at=later,
            ),
        )
        journal.append(
            conn,
            replace(
                _disposal(3, 3, date(2026, 4, 4), 600.0, 100.0),
                book_id="daily",
                known_at=later,
                ingested_at=later,
            ),
        )

    main = _reconcile(export_file, rows=AGREEING)
    assert "ledger of window 1 " in main.output
    assert main.exit_code == 0, main.output
    daily = _cli(
        "paper", "lots-reconcile", "--export", str(export_file), "--tax-year", "2026",
        "--book", "daily", rows=AGREEING,
    )  # fmt: skip
    assert "ledger of window 2 " in daily.output
    assert daily.exit_code == cli.LOTS_RECONCILE_DIFFERENCE_EXIT, daily.output
    nobook = _cli(
        "paper", "lots-reconcile", "--export", str(export_file), "--tax-year", "2026",
        "--book", "ghost", rows=AGREEING,
    )  # fmt: skip
    assert nobook.exit_code == EXIT["no_window"]


def _first_line(
    since: datetime | None,
    now: datetime,
    *,
    others: int = 0,
    halt_item: bool = True,
    overdue: int = 0,
    engaged: bool = True,
    restricted: tuple[str, ...] = (),
) -> str:
    """`_book_first_lines` for one book: `others` more waiting items, `overdue`
    delisting-cash items, and a kill-switch item only when `halt_item`."""
    item = SimpleNamespace(book_id="main", kind="kill_switch_engaged", since=since, command="CMD")
    more = [SimpleNamespace(book_id="main", kind="order_lagging")] * others
    late = [SimpleNamespace(book_id="main")] * overdue
    row = SimpleNamespace(
        book_id="main",
        is_open=True,
        switch_state=SimpleNamespace(engaged=engaged, run_in_progress=False),
        restricted=restricted,
    )
    return cli._book_first_lines(  # type: ignore[arg-type]
        [row], [*([item] if halt_item else []), *more], now, late
    )[0]


def test_first_line_says_restricted_not_halted_for_a_book_with_only_breaks() -> None:
    # #2266 item 12: a book with only breaks is restricted, never "halted"
    now = datetime(2026, 11, 2, 13, tzinfo=UTC)
    line = _first_line(None, now, halt_item=False, engaged=False, restricted=("AAPL",))
    assert line == "main: trading, restricted in AAPL (not halted), 0 issues"
    halted = _first_line(None, now, halt_item=False, engaged=True, restricted=("AAPL",))
    assert halted.startswith("main: halted")


def test_status_prints_an_open_breaks_block() -> None:
    line = ops.BreakLine(
        break_id="1:SEC1:7",
        kinds=("quantity",),
        name="AAPL",
        dollar_size=1234.5,
        first_seen_session=date(2026, 10, 26),
        age=6,
        cause="unattributed",
        state="aged",
        restricted=True,
    )
    data = ops.OpsData(breaks=(line,), closed_breaks=2)
    assert cli._break_lines(data) == [
        "Open breaks (1; 2 closed in this window):",
        "  1:SEC1:7 quantity AAPL: size 1234.50; first seen 2026-10-26; age 6; "
        "cause unattributed; aged; restricted",
    ]
    assert cli._break_lines(ops.OpsData()) == []


def test_first_line_counts_an_overdue_delisting_as_an_issue() -> None:
    now = datetime(2026, 11, 2, 13, tzinfo=UTC)
    assert _first_line(None, now, halt_item=False, overdue=1, engaged=False) == (
        "main: trading, 1 issue"
    )
    assert _first_line(None, now, halt_item=False, overdue=2, engaged=False) == (
        "main: trading, 2 issues"
    )


def test_first_line_engaged_switch_without_a_waiting_item_says_halted_no_command() -> None:
    now = datetime(2026, 11, 2, 13, tzinfo=UTC)
    assert _first_line(None, now, halt_item=False) == "main: halted"
    assert _first_line(None, now, halt_item=False, overdue=1) == "main: halted, 1 other issue"


def test_first_line_counts_halt_days_across_the_fall_back() -> None:
    engaged = datetime(2026, 10, 30, 20, tzinfo=UTC)  # 16:00 ET; clocks fall back 11-01
    now = datetime(2026, 11, 2, 13, tzinfo=UTC)  # 08:00 ET
    assert _first_line(engaged, now) == "main: halted 3 days; run: CMD"
    assert _first_line(engaged, now, others=1) == "main: halted 3 days, 1 other issue; run: CMD"


def test_first_line_with_unknown_halt_time_says_only_halted() -> None:
    assert _first_line(None, datetime(2026, 11, 2, 13, tzinfo=UTC)) == "main: halted; run: CMD"


@pytest.mark.usefixtures("started")
@pytest.mark.parametrize(("status", "code"), [("ok", 0), ("breaks", 0), ("mismatch", 1)])
def test_paper_reconcile_accepts_a_breaks_row_as_a_cash_base_status(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory, status: str, code: int
) -> None:
    from tradepartner.execution import reconcile_run
    from tradepartner.execution.reconcile import Reconciliation

    result = Reconciliation(status, 1.0, (), (), (), ())
    monkeypatch.setattr(reconcile_run, "reconcile_command", lambda *_a, **_k: result)
    out = _paper(clock, factory, "reconcile")
    assert out.exit_code == code, out.output
    assert f"paper reconcile: {status}" in out.output


def test_paper_reconcile_on_fills_lagging_names_the_collector(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    """#2996: a `fills_lagging` reconcile (fills the journal has not collected)
    halts nothing; it still exits non-zero and says `paper resume` or the next
    `paper run` collects them."""
    from tradepartner.execution import reconcile_run
    from tradepartner.execution.reconcile import FILLS_LAGGING, Reconciliation

    result = Reconciliation(FILLS_LAGGING, None, (), ("tp-main-sell-1",), (), ())
    monkeypatch.setattr(reconcile_run, "reconcile_command", lambda *_a, **_k: result)
    out = _paper(clock, factory, "reconcile")
    assert out.exit_code == 1, out.output  # CRASH_EXIT_CODE, as before #2996
    assert "paper reconcile: fills_lagging" in out.output
    assert "`paper resume` (or the next `paper run`) collects them" in out.output


def test_book_sandbox_on_a_store_outside_temp_is_refused_before_any_broker(
    clock: _Clock, factory: _Factory, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: Any
) -> None:
    """The sandbox book runs on a temp COPY of the store only (owner 2026-10-28):
    with the temp root moved away from the store, every book command refuses it
    (exit 2, nothing built, store untouched) and names the rule, no secret."""
    store = Path(_settings().store.path)
    before = _sha256(store)
    elsewhere = Path(tmp_path_factory.mktemp("elsewhere")).resolve()
    monkeypatch.setattr("tradepartner.execution.lock._temp_roots", lambda: {elsewhere})
    out = _paper(clock, factory, "start", "--hypothesis", "h1", "--book", "sandbox")
    assert out.exit_code == 2
    assert "runs only on a temp copy of the store" in out.output
    assert factory.clocks == []
    assert _sha256(store) == before


@pytest.mark.parametrize("book", ["main", "daily"])
def test_paper_start_now_refuses_real_books_without_a_store_write(
    clock: _Clock, factory: _Factory, book: str
) -> None:
    store = Path(_settings().store.path)
    before = _sha256(store)
    out = _paper(clock, factory, "start", "--hypothesis", "h1", "--book", book, "--now")
    assert out.exit_code == 2, out.output
    assert "--now is only for book 'sandbox'" in out.output
    assert factory.clocks == []
    assert _sha256(store) == before


def test_paper_start_now_refuses_unmarked_sandbox_store_without_a_write(
    clock: _Clock, factory: _Factory
) -> None:
    store = Path(_settings().store.path)
    before = _sha256(store)
    out = _paper(clock, factory, "start", "--hypothesis", "h1", "--book", "sandbox", "--now")
    assert out.exit_code == 2, out.output
    assert "temp copy" in out.output
    assert factory.clocks == []
    assert _sha256(store) == before


@pytest.mark.parametrize("args", [["--book", "sandbox"], ["--book", "main"], []])
def test_paper_run_on_a_marked_sandbox_copy_is_refused_unless_book_sandbox_is_valid(
    clock: _Clock,
    factory: _Factory,
    args: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: Any,
) -> None:
    """A bare or other-book `paper run` on a marked copy would trade the real books with
    their real keys: refused with exit 2 before any broker. Book `sandbox` is refused
    when the store is not under the fixed temp root (here a patched-away root)."""
    elsewhere = Path(tmp_path_factory.mktemp("elsewhere")).resolve()
    monkeypatch.setattr("tradepartner.execution.lock._temp_roots", lambda: {elsewhere})
    store = Path(_settings().store.path)
    Path(f"{store}.sandbox").write_text("")
    before = _sha256(store)
    out = _paper(clock, factory, "run", *args)
    assert out.exit_code == 2, out.output
    assert "--book:" in out.output
    assert factory.clocks == []
    assert _sha256(store) == before


def test_status_line_shows_the_net_positions_value() -> None:
    """The `positions` line prints long minus short (#2561); a long-only value
    prints as before."""
    from tradepartner.execution.ops import OpsData

    data = OpsData(
        window=_window(1, datetime(2026, 10, 1, 14, 0, tzinfo=UTC)),
        positions_count=2,
        positions_value=60.0,
    )
    assert "positions 2 (value 60.00); open orders 0; targets 0" in cli._status_lines(data)[2]


def test_status_hides_phase_notes_but_shows_other_run_notes() -> None:
    from tradepartner.execution.ops import OpsData

    raw = "paper_phase first=1; check fill; paper_phase last=2"
    data = OpsData(
        window=_window(1, datetime(2026, 10, 1, 14, 0, tzinfo=UTC)),
        last_run_message=raw,
    )
    lines = cli._status_lines(data)
    assert "last run: check fill" in lines
    assert "paper_phase" not in "\n".join(lines)
    assert "last run:" not in "\n".join(
        cli._status_lines(replace(data, last_run_message="paper_phase first=1"))
    )
    assert data.last_run_message == raw


def test_status_all_hides_phase_notes_but_keeps_other_run_notes() -> None:
    row = SimpleNamespace(
        book_id="main",
        window=SimpleNamespace(window_id=1),
        is_open=True,
        positions_count=0,
        open_orders_count=0,
        switch_state=SimpleNamespace(engaged=False, run_in_progress=False),
        last_run_status="ok",
        last_run_kind="tracking",
        last_run_session=None,
        last_run_has_orders=False,
        next_rebalance_session=None,
        last_run_message="paper_phase started=1; check fill; paper_phase finished=2",
        open_breaks=0,
        restricted=(),
    )
    assert cli._summary_lines((row,), SESSION_CLOCK)[0].endswith("; check fill")
    row.last_run_message = "paper_phase started=1"
    assert "check fill" not in cli._summary_lines((row,), SESSION_CLOCK)[0]
    assert "paper_phase" not in cli._summary_lines((row,), SESSION_CLOCK)[0]


# --- paper cost (T383, #3118 item 3) --------------------------------------------------

_COST = paper_slippage.MeasuredCost(
    slippage=paper_slippage.Slippage(
        buy=paper_slippage.SideSlippage(944, 49.5, 36.3, 120.0),
        sell=paper_slippage.SideSlippage(900, 91.3, 14.4, 200.0),
        overall=paper_slippage.SideSlippage(1844, 61.4, 10.5, 150.0),
        no_bar=2,
        off_session=1,
        pending=3,
        buy_split=paper_slippage.ArrivalSplit(900, 50.0, 0.0, 50.0),
        sell_split=paper_slippage.ArrivalSplit(850, 90.0, 0.0, 90.0),
        overall_split=paper_slippage.ArrivalSplit(1750, 60.0, 0.0, 60.0),
        no_arrival=94,
    ),
    month_end=paper_slippage.SideSlippage(190, 70.0, 5.0, 100.0),
    stop_run=142,
    after_stop=4,
    stop_session=date(2026, 11, 5),
    figure_bp=60.0,
)


def _seed_books() -> None:
    """Windows 1 (`daily`), 2 (`main`) and 3 (`daily`, the latest)."""
    with open_for_write(_settings()) as conn:
        init_schema(conn)
        for book in ("daily", "main", "daily"):
            journal.append(conn, replace(_window(None, WINDOW_START), book_id=book))


@pytest.fixture
def cost_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, datetime]]:
    calls: list[tuple[int, datetime]] = []

    def fake(_conn: object, window_id: int, cutoff: datetime) -> paper_slippage.MeasuredCost:
        calls.append((window_id, cutoff))
        return _COST

    monkeypatch.setattr(paper_slippage, "window_cost", fake)
    return calls


def test_paper_cost_prints_the_sides_the_counts_and_the_figure_for_the_latest_window(
    cost_calls: list[tuple[int, datetime]], clock: _Clock, factory: _Factory
) -> None:
    _seed_books()
    out = _paper(clock, factory, "cost", "--book", "daily")
    assert out.exit_code == 0, out.output
    assert cost_calls == [(3, SESSION_CLOCK)]
    assert "book daily, window 3" in out.stdout
    assert "buys n=944 +49.5; sells n=900 +91.3; pooled n=1844 +61.4" in out.stdout
    assert "left out: 142 orders of stop runs, 4 on or after the stop (stop session " in (
        out.stdout
    )
    assert (
        "split at arrival (open->arrival + arrival->fill = total, orders with an arrival "
        "price): buys n=900 +0.00 + +50.00 = +50.00; sells n=850 +0.00 + +90.00 = +90.00; "
        "pooled n=1750 +0.00 + +60.00 = +60.00; no arrival price 94"
    ) in out.stdout
    assert "counted apart: no bar 2, off session 1, pending 3" in out.stdout
    assert "on sessions a month-end book also traded (in the pool) n=190 +70.0" in out.stdout
    assert "figure to freeze: 60 bp per side (pooled, rounded to 5 bp)" in out.stdout
    assert factory.clocks == []  # no broker is built


def test_paper_cost_window_selects_the_window_and_through_bounds_the_read(
    cost_calls: list[tuple[int, datetime]], clock: _Clock, factory: _Factory
) -> None:
    _seed_books()
    clock.now = datetime(2026, 11, 7, 14, tzinfo=UTC)
    out = _paper(
        clock, factory, "cost", "--book", "daily", "--window", "1", "--through", "2026-11-04"
    )
    assert out.exit_code == 0, out.output
    assert cost_calls == [(1, datetime(2026, 11, 4, 21, tzinfo=UTC))]  # close(11-04)


def test_paper_cost_refuses_another_books_window_a_missing_one_and_a_bad_through(
    cost_calls: list[tuple[int, datetime]], clock: _Clock, factory: _Factory
) -> None:
    _seed_books()
    other = _paper(clock, factory, "cost", "--book", "daily", "--window", "2")
    missing = _paper(clock, factory, "cost", "--book", "daily", "--window", "9")
    no_book = _paper(clock, factory, "cost", "--book", "nobook")
    weekend = _paper(clock, factory, "cost", "--book", "daily", "--through", "2026-11-07")
    assert other.exit_code == cli.PAPER_REFUSAL_EXIT["refused"]
    assert "window 2 is book 'main', not 'daily'" in other.output
    assert (missing.exit_code, no_book.exit_code) == (cli.PAPER_REFUSAL_EXIT["no_window"],) * 2
    assert weekend.exit_code == cli.USAGE_ERROR
    assert cost_calls == []


def test_paper_cost_opens_the_store_read_only_and_writes_nothing(
    cost_calls: list[tuple[int, datetime]],
    clock: _Clock,
    factory: _Factory,
    live: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_books()
    before = _sha256(live)
    opened: list[str] = []
    real = cli.open_read_only

    def read_only(settings: Settings) -> Any:
        opened.append("read_only")
        return real(settings)

    def for_write(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("paper cost opened the store for writing")

    monkeypatch.setattr(cli, "open_read_only", read_only)
    monkeypatch.setattr(cli, "open_for_write", for_write)
    monkeypatch.setattr(cli.store_migrate, "migrate", for_write)
    out = _paper(clock, factory, "cost", "--book", "daily")
    assert out.exit_code == 0, out.output
    assert opened == ["read_only", "read_only"]  # the schema check, then the read
    assert _sha256(live) == before


# --- the exam line and the budget line (plan T381a; ADR 0016 decision 1, #3146) -------

_EXAM_FROZEN = {
    "exam_class": "exam",
    "paper.exam_looks_months": [12, 24, 36],
    "paper.exam_bounds": [4.762, 3.367, 2.75],
    "paper.exam_futility_months": 6,
}


def _make_exam_window(frozen: dict[str, Any]) -> None:
    with open_for_write(_settings()) as conn:
        current = json.loads(
            conn.execute("SELECT frozen_json FROM paper_windows WHERE window_id = 1").fetchone()[0]
        )
        current.pop("exam_class", None)
        conn.execute(
            "UPDATE paper_windows SET frozen_json = ? WHERE window_id = 1",
            [json.dumps({**current, **frozen})],
        )


def _ledger_with(outcome: str) -> str:
    on = "2026-10-30" if outcome == "running" else "2027-10-29"
    return EMPTY_LEDGER + (
        '\n[[exam]]\nseq = 1\nhypothesis = "h1"\nhypothesis_fingerprint = "fp"\n'
        'family = "momentum"\nbook_id = "main"\nwindow_id = 1\nstart_date = 2026-10-30\n'
        'kill_line = "https://github.com/x/y/issues/1#issuecomment-1"\ncampaign_k = -1\n'
        f'outcome = "{outcome}"\noutcome_on = {on}\n'
    )


def _verdict(state: str, month: int | None, next_look: int | None, read: int) -> Any:
    from tradepartner.execution.exam import ExamVerdict

    return ExamVerdict(state, month, next_look, read, ())  # type: ignore[arg-type]


@pytest.mark.usefixtures("started")
@pytest.mark.parametrize(
    ("verdict", "outcome", "line"),
    [
        (
            ("running", None, 12, 3),
            "running",
            "exam: forward return exam running, month 3, next look at month 12; "
            "machine pass, edge unjudged",
        ),
        (
            ("passed", 12, None, 12),
            "running",
            "exam: forward return exam passed by T381, not yet recorded in the ledger; "
            "machine pass, edge unjudged",
        ),
        (("passed", 12, None, 12), "passed", "exam: forward return exam passed at month 12"),
        (
            ("failed_futility", 6, None, 6),
            "failed_futility",
            "exam: forward return exam failed (futility) at month 6; machine pass, edge unjudged",
        ),
        (
            ("failed_void", None, None, 20),
            "failed_void",
            "exam: forward return exam failed (void); machine pass, edge unjudged",
        ),
    ],
)
def test_status_prints_an_exam_window_s_verdict_and_reads_a_pass_only_from_the_ledger(
    monkeypatch: pytest.MonkeyPatch,
    clock: _Clock,
    factory: _Factory,
    verdict: tuple[str, int | None, int | None, int],
    outcome: str,
    line: str,
) -> None:
    from tradepartner.execution import book_stats

    _make_exam_window(_EXAM_FROZEN)
    monkeypatch.setattr(book_stats, "exam_verdict_of", lambda *a, **k: _verdict(*verdict))
    text = _ledger_with(outcome)
    monkeypatch.setattr(
        window, "read_ledger_texts", lambda root=None, *, fetch=True: window.LedgerTexts(text, text)
    )
    out = _paper(clock, factory, "status")
    assert out.exit_code == 0, out.output
    tail = out.output.splitlines()[-2:]
    assert tail == [line, "exam budget 1 of 4 (ledger), 1 exam windows in the store"]


@pytest.mark.usefixtures("started")
def test_status_never_prints_a_pass_without_a_reviewed_ledger(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    """A passed verdict with `origin/main`'s copy unreadable is not "passed"; the
    budget line says the ledger cannot be read."""
    from tradepartner.execution import book_stats

    _make_exam_window(_EXAM_FROZEN)
    monkeypatch.setattr(
        book_stats, "exam_verdict_of", lambda *a, **k: _verdict("passed", 12, None, 12)
    )
    monkeypatch.setattr(
        window,
        "read_ledger_texts",
        lambda root=None, *, fetch=True: window.LedgerTexts(_ledger_with("passed"), None),
    )
    tail = _paper(clock, factory, "status").output.splitlines()[-2:]
    assert tail == [
        "exam: forward return exam passed by T381, not yet recorded in the ledger; "
        "machine pass, edge unjudged",
        "exam budget unreadable (no reviewed ledger), 1 exam windows in the store",
    ]


@pytest.mark.usefixtures("started")
def test_status_labels_a_pre_t381a_exam_window_unexamined_counted(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, factory: _Factory
) -> None:
    monkeypatch.setattr(window, "_forward", lambda _conn, _hyp: True)
    _make_exam_window({})
    tail = _paper(clock, factory, "status").output.splitlines()[-2:]
    assert tail == [
        "exam: exam window, unexamined, counted; machine pass, edge unjudged",
        "exam budget 0 of 4 (ledger), 1 exam windows in the store",
    ]


@pytest.mark.usefixtures("started")
def test_status_reports_an_unreadable_exam_series_as_edge_unjudged(
    clock: _Clock, factory: _Factory
) -> None:
    """The window has no marks, SPY or rates for a month yet: not a crash, not a pass."""
    _make_exam_window(_EXAM_FROZEN)
    out = _paper(clock, factory, "status")
    assert out.exit_code == 0, out.output
    exam = out.output.splitlines()[-2]
    assert exam.startswith("exam: forward return exam ")
    assert exam.endswith("machine pass, edge unjudged")
