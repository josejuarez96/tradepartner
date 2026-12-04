"""Tests for `execution.alerts` (Phase 4 plan T57, spec req 11).

The `alerts` row exists before any delivery call (inspected from a fake channel);
both dedupe rules; a raising channel leaves a failed delivery row and the caller's
status unchanged; `osascript` and SMTP receive the message through fakes; no secret
in a delivery error; the non-store path writes nothing to the store; every kind in
the spec's list is accepted and any other refused.
"""

from __future__ import annotations

import re
import smtplib
import ssl
import subprocess
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any, ClassVar

import duckdb
import pytest
from pydantic import ValidationError

from tradepartner.config import Settings
from tradepartner.execution import alerts
from tradepartner.execution.alerts import ALERT_KINDS, Alerter
from tradepartner.store import schema

_NOW = datetime(2026, 10, 1, 21, 0, tzinfo=UTC)
_SESSION = date(2026, 10, 1)
_SECRETS = {
    "alert_smtp_host": "smtp.example.test:587",
    "alert_smtp_user": "owner-login@example.test",
    "alert_smtp_password": "hunter2-very-secret",
    "alert_email_to": "owner-inbox@example.test",
}

#: The spec's req 11 list, typed out again so a change to either side fails here.
SPEC_KINDS = (
    "run_failed",
    "halted",
    "stale_data",
    "kill_switch",
    "kill_switch_write_failed",
    "reconciliation",
    "rejection_cap",
    "skip_cap",
    "missed_run",
    "missed_rebalance",
    "drawdown",
    "unspent_cash",
    "locked",
    "no_window",
    "lot_ledger",  # #366 Q5 (a), 2026-10-01
    "stale_mark",  # #1763, 2026-10-18
    "missing_candidate_bar",  # #1997, 2026-10-20 (paper spec amendment, req 11)
    "skipped",  # T202, 2026-10-18 (paper spec amendment items 2 and 11, ADR 0023 D2)
    "pending_unresolved",  # T202b, 2026-10-18 (paper spec amendment items 4 and 11)
    "reconcile_break",  # T284, 2026-10-26 (paper spec amendment #2266, items 4 and 12)
    "pick_guard",  # #3940, 2026-12-04 (owner's word): pick-book guard events
)


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = duckdb.connect(":memory:")
    schema.init_schema(c)
    try:
        yield c
    finally:
        c.close()


_TIMEOUT = 7.5


def _settings(channels: Sequence[str] = ("store", "macos"), **secrets: str) -> Settings:
    alerts_config = {"channels": list(channels), "delivery_timeout_seconds": _TIMEOUT}
    return Settings(_env_file=None, alerts=alerts_config, **secrets)  # type: ignore[call-arg]


class FakeRunner:
    """Stands in for `subprocess.run`: records each call, optionally raises, and can
    look at the store when called."""

    def __init__(self, conn: duckdb.DuckDBPyConnection | None = None, fail: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.alerts_seen: list[int] = []
        self.conn, self.fail = conn, fail

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(args)
        if self.conn is not None:
            (count,) = self.conn.execute("SELECT COUNT(*) FROM alerts").fetchone()  # type: ignore[misc]
            self.alerts_seen.append(count)
        if self.fail:
            raise subprocess.CalledProcessError(1, args, stderr=b"osascript: boom")
        assert kwargs.get("check") is True and kwargs.get("timeout") == _TIMEOUT
        return subprocess.CompletedProcess(args, 0)


class FakeSMTP:
    """Stands in for `smtplib.SMTP`; records what was sent. Like the real client,
    the host it is built with is the one STARTTLS verifies the certificate
    against, so it must carry no port (#394)."""

    instances: ClassVar[list[FakeSMTP]] = []
    fail_login_with: ClassVar[Exception | None] = None
    fail_quit_with: ClassVar[Exception | None] = None

    def __init__(self, host: str, port: int = 0, *, timeout: float) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self.tls = False
        self.closed = False
        self.logins: list[tuple[str, str]] = []
        self.sent: list[EmailMessage] = []
        FakeSMTP.instances.append(self)

    def quit(self) -> None:
        self.closed = True
        if FakeSMTP.fail_quit_with is not None:
            raise FakeSMTP.fail_quit_with

    def close(self) -> None:
        self.closed = True

    def starttls(self, *, context: ssl.SSLContext | None = None) -> None:
        assert context is not None, "STARTTLS must use a verifying context"
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        self.tls = True

    def login(self, user: str, password: str) -> None:
        assert self.tls, "credentials must never be sent before STARTTLS"
        if FakeSMTP.fail_login_with is not None:
            raise FakeSMTP.fail_login_with
        self.logins.append((user, password))

    def send_message(self, message: EmailMessage) -> None:
        assert self.tls, "credentials must never be sent before STARTTLS"
        self.sent.append(message)


@pytest.fixture(autouse=True)
def _reset_smtp() -> Iterator[None]:
    FakeSMTP.instances = []
    FakeSMTP.fail_login_with = None
    FakeSMTP.fail_quit_with = None
    yield


def _alerter(conn: duckdb.DuckDBPyConnection, settings: Settings, **kwargs: Any) -> Alerter:
    kwargs.setdefault("runner", FakeRunner())
    kwargs.setdefault("smtp", FakeSMTP)
    return Alerter(settings, conn, lambda: _NOW, **kwargs)


def _deliveries(conn: duckdb.DuckDBPyConnection) -> list[tuple[int, str, bool, str | None]]:
    return conn.execute(
        "SELECT alert_id, channel, ok, error FROM alert_deliveries ORDER BY alert_id, channel"
    ).fetchall()


# --- kinds ---------------------------------------------------------------------------------


def test_the_kind_set_is_the_spec_list() -> None:
    assert ALERT_KINDS == SPEC_KINDS


@pytest.mark.parametrize("kind", SPEC_KINDS)
def test_every_spec_kind_is_accepted_by_its_path(
    conn: duckdb.DuckDBPyConnection, kind: str
) -> None:
    alerter = _alerter(conn, _settings())
    if kind == "kill_switch_write_failed":
        alerter.deliver_without_store(kind, "the switch row could not be written")
    elif kind in ("locked", "no_window", "pick_guard"):
        assert alerter.write(kind, None, _SESSION, "m") is not None
    else:
        assert alerter.write(kind, 7, _SESSION, "m") is not None


@pytest.mark.parametrize("kind", ["run_failure", "", "HALTED", "email"])
def test_any_other_kind_is_refused(conn: duckdb.DuckDBPyConnection, kind: str) -> None:
    alerter = _alerter(conn, _settings())
    with pytest.raises(ValueError, match="kind"):
        alerter.write(kind, 7, _SESSION, "m")
    with pytest.raises(ValueError, match="kind"):
        alerter.deliver_without_store(kind, "m")
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone() == (0,)


def test_each_path_refuses_the_other_paths_kinds(conn: duckdb.DuckDBPyConnection) -> None:
    alerter = _alerter(conn, _settings())
    with pytest.raises(ValueError, match="deliver_without_store"):
        alerter.write("kill_switch_write_failed", 7, _SESSION, "m")
    with pytest.raises(ValueError, match="kill_switch_write_failed"):
        alerter.deliver_without_store("halted", "m")
    with pytest.raises(ValueError, match="run"):
        alerter.write("halted", None, _SESSION, "m")
    with pytest.raises(ValueError, match="run"):
        alerter.write("no_window", 7, _SESSION, "m")


def test_an_event_kind_has_no_run_and_is_never_deduped(conn: duckdb.DuckDBPyConnection) -> None:
    """#3940: each pick-guard event is its own alert, even twice on one day and book."""
    alerter = _alerter(conn, _settings())
    with pytest.raises(ValueError, match="no run"):
        alerter.write("pick_guard", 7, _SESSION, "m")
    first = alerter.write("pick_guard", None, _SESSION, "engaged", book_id="picksfast")
    second = alerter.write("pick_guard", None, _SESSION, "engaged", book_id="picksfast")
    assert first != second
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone() == (2,)


def test_only_the_fallback_kinds_may_skip_the_store(conn: duckdb.DuckDBPyConnection) -> None:
    alerter = _alerter(conn, _settings(["store", "macos"]))
    assert [d.channel for d in alerter.deliver_without_store("pick_guard", "m")] == ["macos"]
    with pytest.raises(ValueError, match="bypass the store"):
        alerter.deliver_without_store("drawdown", "m")
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone() == (0,)


# --- ordering and dedupe ---------------------------------------------------------------------


def test_the_row_exists_before_any_delivery_call(conn: duckdb.DuckDBPyConnection) -> None:
    runner = FakeRunner(conn)
    alerter = _alerter(conn, _settings(["store", "macos"]), runner=runner)
    alerter.write("halted", 7, _SESSION, "run 7 halted")
    assert runner.alerts_seen == [1]
    ((alert_id, kind, run_id, session, message, at, known_at),) = conn.execute(
        'SELECT alert_id, kind, run_id, session, message, "at", known_at FROM alerts'
    ).fetchall()
    assert (kind, run_id, session, message) == ("halted", 7, _SESSION, "run 7 halted")
    assert at == known_at == _NOW
    assert _deliveries(conn) == [(alert_id, "macos", True, None), (alert_id, "store", True, None)]


def test_run_scoped_kinds_dedupe_on_kind_and_run(conn: duckdb.DuckDBPyConnection) -> None:
    runner = FakeRunner()
    alerter = _alerter(conn, _settings(["store", "macos"]), runner=runner)
    first = alerter.write("halted", 7, _SESSION, "a")
    assert alerter.write("halted", 7, _SESSION, "again") == first
    assert alerter.write("halted", 8, _SESSION, "b") != first
    assert alerter.write("drawdown", 7, _SESSION, "c") != first
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone() == (3,)
    assert len(runner.calls) == 3  # the duplicate is not delivered again


def test_no_window_and_locked_dedupe_on_kind_and_session(conn: duckdb.DuckDBPyConnection) -> None:
    alerter = _alerter(conn, _settings())
    first = alerter.write("no_window", None, _SESSION, "a")
    assert alerter.write("no_window", None, _SESSION, "b") == first
    assert alerter.write("no_window", None, date(2026, 10, 2), "c") != first
    assert alerter.write("locked", None, _SESSION, "d") != first
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone() == (3,)


@pytest.mark.parametrize("kind", ["no_window", "locked"])
def test_session_scoped_kinds_dedupe_per_book_kind_and_session(
    conn: duckdb.DuckDBPyConnection, kind: str
) -> None:
    """ADR 0017 B.6 (plan T154): one book's `locked` or `no_window` never hides
    another's on the same session; within a book the dedupe is as before."""
    runner = FakeRunner()
    alerter = _alerter(conn, _settings(["store", "macos"]), runner=runner)
    main = alerter.write(kind, None, _SESSION, "main")
    other = alerter.write(kind, None, _SESSION, "b", book_id="b")
    assert other != main
    assert alerter.write(kind, None, _SESSION, "main again") == main
    assert alerter.write(kind, None, _SESSION, "main again", book_id="main") == main
    assert alerter.write(kind, None, _SESSION, "b again", book_id="b") == other
    assert alerter.write(kind, None, date(2026, 10, 2), "b next", book_id="b") not in (main, other)
    assert conn.execute(
        "SELECT alert_id, book_id, message FROM alerts ORDER BY alert_id"
    ).fetchall() == [(main, "main", "main"), (other, "b", "b"), (other + 1, "b", "b next")]
    assert len(runner.calls) == 3  # each duplicate is not delivered again


def test_a_run_scoped_alert_journals_its_book(conn: duckdb.DuckDBPyConnection) -> None:
    alerter = _alerter(conn, _settings())
    main = alerter.write("halted", 7, _SESSION, "a")
    other = alerter.write("halted", 8, _SESSION, "b", book_id="b")
    assert conn.execute("SELECT alert_id, book_id FROM alerts ORDER BY alert_id").fetchall() == [
        (main, "main"),
        (other, "b"),
    ]


@pytest.mark.parametrize("kind,run_id", [("locked", None), ("halted", 7)])
def test_a_book_outside_the_token_grammar_is_refused_before_any_row(
    conn: duckdb.DuckDBPyConnection, kind: str, run_id: int | None
) -> None:
    runner = FakeRunner()
    alerter = _alerter(conn, _settings(["store", "macos"]), runner=runner)
    with pytest.raises(ValueError, match="book_id"):
        alerter.write(kind, run_id, _SESSION, "m", book_id="b-1")
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone() == (0,)
    assert runner.calls == []


# --- channels ------------------------------------------------------------------------------


def test_a_raising_channel_leaves_a_failed_row_and_never_raises(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    alerter = _alerter(conn, _settings(["store", "macos"]), runner=FakeRunner(fail=True))
    alert_id = alerter.write("halted", 7, _SESSION, "m")
    ((_, channel, ok, error), store_row) = [d for d in _deliveries(conn) if d[1] == "macos"] + [
        d for d in _deliveries(conn) if d[1] == "store"
    ]
    assert (channel, ok) == ("macos", False)
    assert error is not None and "CalledProcessError" in error
    assert store_row == (alert_id, "store", True, None)


def test_a_failed_osascript_records_its_stderr_scrubbed(conn: duckdb.DuckDBPyConnection) -> None:
    """`CalledProcessError`'s text omits stderr, which carries the cause (#402);
    a secret in it is still masked."""

    class Refusing(FakeRunner):
        def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.CalledProcessError(
                1, args, stderr=b"Not authorized to send Apple events to hunter2-very-secret\n"
            )

    alerter = _alerter(conn, _settings(["store", "macos"], **_SECRETS), runner=Refusing())
    alerter.write("halted", 7, _SESSION, "m")
    ((_, _, ok, error),) = [d for d in _deliveries(conn) if d[1] == "macos"]
    assert not ok and error is not None
    assert "CalledProcessError" in error and "Not authorized to send Apple events to ***" in error
    assert "hunter2" not in error


def test_osascript_receives_the_message_escaped(conn: duckdb.DuckDBPyConnection) -> None:
    runner = FakeRunner()
    alerter = _alerter(conn, _settings(["store", "macos"]), runner=runner)
    alerter.write("halted", 7, _SESSION, 'run 7 said "stop" \\ now')
    ((program, flag, script),) = runner.calls
    assert (program, flag) == ("osascript", "-e")
    assert 'display notification "run 7 said \\"stop\\" \\\\ now"' in script
    assert "halted" in script


def test_email_is_sent_over_starttls_to_the_configured_address(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    alerter = _alerter(conn, _settings(["store", "email"], **_SECRETS))
    alert_id = alerter.write("drawdown", 7, _SESSION, "equity below the peak")
    (smtp,) = FakeSMTP.instances
    assert (smtp.host, smtp.port) == ("smtp.example.test", 587)
    assert smtp.tls and smtp.timeout == _TIMEOUT and smtp.closed
    assert smtp.logins == [("owner-login@example.test", "hunter2-very-secret")]
    (message,) = smtp.sent
    assert message["To"] == "owner-inbox@example.test"
    assert "drawdown" in message["Subject"]
    assert "equity below the peak" in message.get_content()
    assert (alert_id, "email", True, None) in _deliveries(conn)


@pytest.mark.parametrize(
    ("setting", "host", "port"),
    [
        ("smtp.example.test:587", "smtp.example.test", 587),
        ("smtp.example.test:2525", "smtp.example.test", 2525),
        ("smtp.example.test", "smtp.example.test", 587),
        (" smtp.example.test : 465 ", "smtp.example.test", 465),
    ],
)
def test_the_port_is_split_off_the_host_starttls_verifies(
    conn: duckdb.DuckDBPyConnection, setting: str, host: str, port: int
) -> None:
    """`smtplib.SMTP(host)` keeps `host` whole as the STARTTLS `server_hostname`,
    so `host:587` could never match a certificate (#394): the client gets the bare
    host and the port separately; no port means 587 (submission)."""
    alerter = _alerter(
        conn, _settings(["store", "email"], **{**_SECRETS, "alert_smtp_host": setting})
    )
    alert_id = alerter.write("drawdown", 7, _SESSION, "m")
    (smtp,) = FakeSMTP.instances
    assert (smtp.host, smtp.port) == (host, port)
    assert (alert_id, "email", True, None) in _deliveries(conn)


def test_the_real_client_verifies_the_bare_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Against `smtplib.SMTP` itself: the hostname STARTTLS would verify is the
    host without its port. `connect` is stubbed, so no socket is opened."""
    monkeypatch.setattr(smtplib.SMTP, "connect", lambda self, host, port: (220, b"ok"))
    client = smtplib.SMTP(*alerts._smtp_address("smtp.example.test:587"), timeout=_TIMEOUT)
    assert client._host == "smtp.example.test"  # what starttls() passes as server_hostname


@pytest.mark.parametrize(
    "setting", ["smtp.example.test:", "smtp.example.test:abc", "h:0", "h:70000", ":587"]
)
def test_a_malformed_host_is_a_failed_delivery(
    conn: duckdb.DuckDBPyConnection, setting: str
) -> None:
    alerter = _alerter(
        conn, _settings(["store", "email"], **{**_SECRETS, "alert_smtp_host": setting})
    )
    alerter.write("drawdown", 7, _SESSION, "m")
    assert FakeSMTP.instances == []
    ((_, _, ok, error),) = [d for d in _deliveries(conn) if d[1] == "email"]
    assert not ok and error is not None and "ALERT_SMTP_HOST" in error


def test_a_failed_quit_after_the_send_is_still_delivered(conn: duckdb.DuckDBPyConnection) -> None:
    """The server accepted the message; a non-221 reply to QUIT (#403) must not
    turn it into a failed delivery. The connection is closed either way."""
    FakeSMTP.fail_quit_with = smtplib.SMTPResponseException(421, b"closing")
    alerter = _alerter(conn, _settings(["store", "email"], **_SECRETS))
    alert_id = alerter.write("drawdown", 7, _SESSION, "m")
    (smtp,) = FakeSMTP.instances
    assert len(smtp.sent) == 1 and smtp.closed
    assert (alert_id, "email", True, None) in _deliveries(conn)


def test_a_failed_send_still_closes_and_records_the_send_error(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    FakeSMTP.fail_login_with = smtplib.SMTPAuthenticationError(535, b"bad credentials")
    FakeSMTP.fail_quit_with = smtplib.SMTPServerDisconnected("gone")
    alerter = _alerter(conn, _settings(["store", "email"], **_SECRETS))
    alerter.write("drawdown", 7, _SESSION, "m")
    (smtp,) = FakeSMTP.instances
    assert smtp.closed
    ((_, _, ok, error),) = [d for d in _deliveries(conn) if d[1] == "email"]
    assert not ok and error is not None and "SMTPAuthenticationError" in error


def test_from_defaults_to_the_login_and_follows_alert_email_from(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """Relays whose login is not a mailbox (`apikey`) need a separate sender (#404)."""
    _alerter(conn, _settings(["store", "email"], **_SECRETS)).write("drawdown", 7, _SESSION, "m")
    relay = {**_SECRETS, "alert_smtp_user": "apikey", "alert_email_from": "alerts@example.test"}
    _alerter(conn, _settings(["store", "email"], **relay)).write("drawdown", 8, _SESSION, "m")
    first, second = FakeSMTP.instances
    assert first.sent[0]["From"] == "owner-login@example.test"
    assert second.sent[0]["From"] == "alerts@example.test"
    assert second.logins == [("apikey", "hunter2-very-secret")]


def test_email_is_skipped_when_unset(conn: duckdb.DuckDBPyConnection) -> None:
    # `macos` is also listed so `Settings` loads (#544: `email` alone with a
    # partial config now refuses at config load, tested in test_config.py);
    # `_email_configured` is still exercised here as the delivery-time defense.
    partial = {k: v for k, v in _SECRETS.items() if k != "alert_smtp_password"}
    alerter = _alerter(conn, _settings(["store", "macos", "email"], **partial))
    alert_id = alerter.write("drawdown", 7, _SESSION, "m")
    assert FakeSMTP.instances == []
    ((_, _, ok, error),) = [d for d in _deliveries(conn) if d[1] == "email"]
    assert not ok and error is not None and "not configured" in error
    assert (alert_id, "store", True, None) in _deliveries(conn)


def test_no_secret_in_a_delivery_error(conn: duckdb.DuckDBPyConnection) -> None:
    FakeSMTP.fail_login_with = RuntimeError(
        f"535 auth failed for {_SECRETS['alert_smtp_user']} with {_SECRETS['alert_smtp_password']} "
        f"to {_SECRETS['alert_email_to']}"
    )
    alerter = _alerter(conn, _settings(["store", "email"], **_SECRETS))
    alerter.write("drawdown", 7, _SESSION, "m")
    ((_, _, ok, error),) = [d for d in _deliveries(conn) if d[1] == "email"]
    assert not ok and error is not None and "535 auth failed" in error
    for secret in ("owner-login@example.test", "hunter2-very-secret", "owner-inbox@example.test"):
        assert secret not in error
    assert "hunter2" not in repr(alerter)


# --- the non-store path ------------------------------------------------------------------------


def test_deliver_without_store_writes_nothing_to_the_store(conn: duckdb.DuckDBPyConnection) -> None:
    runner = FakeRunner()
    alerter = _alerter(conn, _settings(["store", "macos", "email"], **_SECRETS), runner=runner)
    outcomes = alerter.deliver_without_store("kill_switch_write_failed", "the switch row failed")
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM alert_deliveries").fetchone() == (0,)
    assert len(runner.calls) == 1 and len(FakeSMTP.instances) == 1
    assert [(o.channel, o.ok) for o in outcomes] == [("macos", True), ("email", True)]


def test_deliver_without_store_never_returns_empty_for_a_valid_config(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """#416/#515: `AlertsConfig` now requires a non-store channel, so a `store`-only
    config is rejected at load, and a valid `Settings` always gives
    `deliver_without_store` at least one channel to try."""
    with pytest.raises(ValidationError, match="non-store"):
        _settings(["store"])
    alerter = _alerter(conn, _settings(["store", "macos"]))
    outcomes = alerter.deliver_without_store("kill_switch_write_failed", "the switch row failed")
    assert outcomes != []


def test_deliver_without_store_never_raises_and_works_on_a_closed_store() -> None:
    conn = duckdb.connect(":memory:")
    conn.close()
    alerter = Alerter(
        _settings(["store", "macos"]),
        conn,
        lambda: _NOW,
        runner=FakeRunner(fail=True),
        smtp=FakeSMTP,
    )
    (outcome,) = alerter.deliver_without_store("kill_switch_write_failed", "m")
    assert outcome.channel == "macos" and not outcome.ok


def test_a_raising_clock_still_writes_the_alert(conn: duckdb.DuckDBPyConnection) -> None:
    """The alert for a `ClockError` halt must still land: the stamp falls back to
    `store.db.utc_now()`, as the halt path's rows do (spec Definitions)."""

    def broken() -> datetime:
        raise OSError("clock gone")

    alerter = Alerter(_settings(), conn, broken, runner=FakeRunner(), smtp=FakeSMTP)
    assert alerter.write("halted", 7, _SESSION, "m") is not None


def test_the_module_has_no_secret_logging() -> None:
    """No `print` or logging call in the module takes a settings secret."""
    text = alerts.__loader__.get_source(alerts.__name__)  # type: ignore[union-attr]
    assert text is not None
    assert "get_secret_value()" in text  # secrets are unwrapped only where used
    for line in text.splitlines():
        if "get_secret_value" in line:
            assert not re.search(r"\b(logging|logger|log\.|print)\b|\blog\(", line)


# --- stamps --------------------------------------------------------------------------------


def _stamps(conn: duckdb.DuckDBPyConnection) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    alert_rows = conn.execute('SELECT "at", known_at, ingested_at FROM alerts').fetchall()
    delivery_rows = conn.execute(
        'SELECT "at", known_at, ingested_at FROM alert_deliveries'
    ).fetchall()
    return alert_rows, delivery_rows


def test_rows_are_stamped_with_the_clock_reading_in_utc(conn: duckdb.DuckDBPyConnection) -> None:
    eastern = timezone(timedelta(hours=-4))
    alerter = Alerter(
        _settings(["store", "macos"]),
        conn,
        lambda: _NOW.astimezone(eastern),
        runner=FakeRunner(),
        smtp=FakeSMTP,
    )
    alerter.write("halted", 7, _SESSION, "m")
    alert_rows, delivery_rows = _stamps(conn)
    assert alert_rows == [(_NOW, _NOW, _NOW)]
    assert delivery_rows == [(_NOW, _NOW, _NOW)] * 2


def test_a_clock_fault_never_reads_the_clock(conn: duckdb.DuckDBPyConnection) -> None:
    """After a `ClockError` the clock may return well-formed nonsense (a year
    ahead, say): with `clock_fault=True` it is never called and every stamp is
    `utc_now()`."""
    calls: list[datetime] = []
    ahead = _NOW + timedelta(days=365)

    def implausible() -> datetime:
        calls.append(ahead)
        return ahead

    alerter = Alerter(
        _settings(["store", "macos"]), conn, implausible, runner=FakeRunner(), smtp=FakeSMTP
    )
    before = datetime.now(UTC)
    alerter.write("halted", 7, _SESSION, "m", clock_fault=True)
    after = datetime.now(UTC)
    assert calls == []
    alert_rows, delivery_rows = _stamps(conn)
    for row in alert_rows + delivery_rows:
        assert all(before <= stamp <= after for stamp in row)


@pytest.mark.parametrize("reading", ["raises", "naive"])
def test_a_broken_clock_falls_back_to_utc_now(
    conn: duckdb.DuckDBPyConnection, reading: str
) -> None:
    def clock() -> datetime:
        if reading == "raises":
            raise OSError("clock gone")
        return datetime(2026, 10, 1, 21, 0)  # noqa: DTZ001 (a naive reading on purpose)

    before = datetime.now(UTC)
    Alerter(_settings(), conn, clock, runner=FakeRunner(), smtp=FakeSMTP).write(
        "halted", 7, _SESSION, "m"
    )
    ((at, known_at, ingested_at),), _ = _stamps(conn)
    assert at.tzinfo is not None and before <= at == known_at == ingested_at <= datetime.now(UTC)


# --- secrets in messages ---------------------------------------------------------------------


def test_secrets_are_masked_in_the_message_before_it_is_stored_or_sent(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """An emitter may pass an exception's text; a key in it never reaches the
    store, the notification or the email."""
    runner = FakeRunner()
    alerter = _alerter(
        conn,
        _settings(["store", "macos", "email"], alpaca_paper_api_key="PKFAKEKEY123", **_SECRETS),
        runner=runner,
    )
    alerter.write("run_failed", 7, _SESSION, "401 for key pkfakekey123 and HUNTER2-VERY-SECRET")
    ((message,),) = conn.execute("SELECT message FROM alerts").fetchall()
    ((_, _, script),) = runner.calls
    (smtp,) = FakeSMTP.instances
    for text in (message, script, smtp.sent[0].get_content()):
        assert "pkfakekey123" not in text.lower() and "hunter2" not in text.lower()
        assert "401 for key ***" in text
    outcomes = alerter.deliver_without_store("kill_switch_write_failed", "key PKFAKEKEY123")
    assert all(o.ok for o in outcomes)
    assert "PKFAKEKEY123" not in runner.calls[-1][2]


def test_a_secret_is_masked_in_errors_in_any_case_or_repr_form(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    secrets = {**_SECRETS, "alert_smtp_password": "pa'ss\\word"}
    FakeSMTP.fail_login_with = RuntimeError(
        f"refused {secrets['alert_email_to'].upper()} {secrets['alert_smtp_password']!r}"
    )
    alerter = _alerter(conn, _settings(["store", "email"], **secrets))
    alerter.write("drawdown", 7, _SESSION, "m")
    ((_, _, ok, error),) = [d for d in _deliveries(conn) if d[1] == "email"]
    assert not ok and error is not None and "refused" in error
    assert "OWNER-INBOX" not in error and "word" not in error


@pytest.mark.parametrize("blank", [" ", "  \t", "\n"])
def test_a_blank_secret_masks_nothing(conn: duckdb.DuckDBPyConnection, blank: str) -> None:
    """A whitespace-only secret (an `.env` line like `ALERT_SMTP_USER=' '`) must not
    turn every space of the message into the mask (#417); `config.secret_values`
    drops it, as the other scrubbers do."""
    alerter = _alerter(
        conn, _settings(alert_smtp_user=blank, alert_email_to="owner-inbox@example.test")
    )
    alerter.write(
        "halted", 7, _SESSION, "kill switch write failed at run 7 for owner-inbox@example.test"
    )
    ((message,),) = conn.execute("SELECT message FROM alerts").fetchall()
    assert message == "kill switch write failed at run 7 for ***"


def test_a_padded_secret_is_masked_by_its_stripped_value(conn: duckdb.DuckDBPyConnection) -> None:
    alerter = _alerter(conn, _settings(alert_smtp_password="  hunter2-very-secret  "))
    alerter.write("halted", 7, _SESSION, "auth hunter2-very-secret refused")
    ((message,),) = conn.execute("SELECT message FROM alerts").fetchall()
    assert message == "auth *** refused"


# --- #1440: the raw-clock note and run_failed before the run row -----------------------------


@pytest.mark.parametrize("reading", ["raises", "naive", "clock_fault"])
def test_a_raw_clock_stamp_is_noted_in_the_message(
    conn: duckdb.DuckDBPyConnection, reading: str
) -> None:
    """#1440 Q1 (owner, 2026-10-10): when the clock fails, the alert is stamped by
    the raw clock (`utc_now()`) with a note saying so, in the stored message and
    in what each channel is sent."""

    def clock() -> datetime:
        if reading == "raises":
            raise OSError("clock gone")
        return datetime(2026, 10, 1, 21, 0)  # noqa: DTZ001 (a naive reading on purpose)

    runner = FakeRunner()
    Alerter(_settings(), conn, clock, runner=runner, smtp=FakeSMTP).write(
        "halted", 7, _SESSION, "m", clock_fault=reading == "clock_fault"
    )
    ((message,),) = conn.execute("SELECT message FROM alerts").fetchall()
    assert message.startswith("m; ") and alerts.RAW_CLOCK_NOTE in message
    ((_, _, script),) = runner.calls
    assert alerts.RAW_CLOCK_NOTE in script


def test_a_good_clock_adds_no_note(conn: duckdb.DuckDBPyConnection) -> None:
    _alerter(conn, _settings()).write("halted", 7, _SESSION, "m")
    assert conn.execute("SELECT message FROM alerts").fetchall() == [("m",)]


def test_run_failed_may_have_no_run_and_then_dedupes_per_book_and_session(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """#1440 Q2 (owner, 2026-10-10): a failure before the run row exists sends
    `run_failed` with no run id, deduped on (book, kind, session) as `locked`
    is; every other run-scoped kind still needs a run."""
    alerter = _alerter(conn, _settings())
    with_run = alerter.write("run_failed", 7, _SESSION, "d")
    first = alerter.write("run_failed", None, _SESSION, "a")
    assert first != with_run  # a run's own alert never hides a pre-run failure
    assert alerter.write("run_failed", None, _SESSION, "again") == first
    assert alerter.write("run_failed", None, _SESSION, "b", book_id="daily") != first
    assert alerter.write("run_failed", None, date(2026, 10, 2), "c") != first
    rows = conn.execute("SELECT run_id, book_id FROM alerts ORDER BY alert_id").fetchall()
    assert rows == [(7, "main"), (None, "main"), (None, "daily"), (None, "main")]
    for kind in ("halted", "stale_data", "kill_switch", "drawdown"):
        with pytest.raises(ValueError, match="run"):
            alerter.write(kind, None, _SESSION, "m")


# --- reconcile_break (paper spec #2266 item 12; T284) --------------------------------


def _break_event(
    event: str,
    event_id: int,
    *,
    break_id: str = "1:SEC_A:3",
    first_seen: date = date(2026, 10, 1),
    known_at: datetime = _NOW,
) -> Any:
    from tradepartner.store.journal import ReconcileBreakRow

    return ReconcileBreakRow(
        event_id=event_id,
        break_id=break_id,
        window_id=1,
        book_id="main",
        event=event,
        parts_json='[{"kind": "quantity", "cause": "corporate_action"}]',
        cause="corporate_action",
        security_id="SEC_A",
        symbol="AAA",
        dollar_size=40.0,
        material=True,
        first_seen_session=first_seen,
        reconciliation_id=3,
        known_at=known_at,
        ingested_at=known_at,
    )


def test_break_age_counts_sessions_through_s_both_ends() -> None:
    thursday = date(2026, 10, 1)
    assert alerts.break_age(thursday, thursday) == 1
    assert alerts.break_age(thursday, date(2026, 10, 5)) == 3  # Thu, Fri, Mon
    assert alerts.break_age(thursday, date(2026, 9, 30)) == 0


def test_the_message_names_new_and_aged_breaks_and_skips_old_young_and_closed_ones() -> None:
    before = _NOW - timedelta(days=1)
    new = _break_event("opened", 1, break_id="1:NEW:1")
    old_young = _break_event("opened", 2, break_id="1:OLD:1", known_at=before - timedelta(hours=1))
    aged = _break_event(
        "observed", 3, break_id="1:AGED:1", first_seen=date(2026, 9, 1), known_at=before
    )
    closed = _break_event("opened", 4, break_id="1:SHUT:1")
    shut = _break_event("trued_up", 5, break_id="1:SHUT:1")
    message = alerts.reconcile_break_message(
        [new, old_young, aged, closed, shut],
        book_id="main",
        session=_SESSION,
        max_age_sessions=5,
        opened_after=before,
    )
    assert message is not None
    assert "1:NEW:1" in message and "1:AGED:1" in message and "AGED past 5" in message
    assert "1:OLD:1" not in message and "1:SHUT:1" not in message
    assert 'tradepartner paper true-up --book main --break 1:NEW:1 --reason "<why>"' in message
    assert (
        alerts.reconcile_break_message(
            [old_young], book_id="main", session=_SESSION, max_age_sessions=5, opened_after=before
        )
        is None
    )


def test_a_reconcile_break_alert_is_deduped_per_run(conn: duckdb.DuckDBPyConnection) -> None:
    alerter = _alerter(conn, _settings())
    first = alerter.write("reconcile_break", 7, _SESSION, "one")
    assert alerter.write("reconcile_break", 7, _SESSION, "two") == first
    assert alerter.write("reconcile_break", 8, _SESSION, "next run") != first
    with pytest.raises(ValueError, match="run"):
        alerter.write("reconcile_break", None, _SESSION, "no run")


def test_a_break_is_aged_only_past_the_limit_not_at_it() -> None:
    # first seen Thu 2026-10-01: 5 sessions old on Wed 10-07, 6 on Thu 10-08
    event = _break_event("opened", 1)
    assert not alerts.is_aged(event, date(2026, 10, 7), 5)
    assert alerts.is_aged(event, date(2026, 10, 8), 5)
    assert not alerts.is_aged(_break_event("trued_up", 2), date(2026, 12, 1), 5)


def test_the_cut_skips_runs_that_wrote_no_break_alert() -> None:
    # safety review of PR #2916: a break opened by a run that then halted is still
    # new to the next run, so the cut is the last run ended through `_finish`
    ok_at, halted_at = _NOW - timedelta(days=2), _NOW - timedelta(days=1)
    runs = [("ok", ok_at), ("halted", halted_at), ("failed", _NOW), ("stale", _NOW)]
    assert alerts.break_alert_cut(runs) == ok_at
    assert alerts.break_alert_cut([("skipped_kill_switch", halted_at)]) == halted_at
    assert alerts.break_alert_cut([("halted", halted_at)]) is None
    opened_in_halted_run = _break_event("opened", 1, known_at=halted_at - timedelta(hours=1))
    message = alerts.reconcile_break_message(
        [opened_in_halted_run],
        book_id="main",
        session=_SESSION,
        max_age_sessions=5,
        opened_after=alerts.break_alert_cut(runs),
    )
    assert message is not None and "1:SEC_A:3" in message


def test_a_reopened_break_is_named_again() -> None:
    before = _NOW - timedelta(days=1)
    rows = [
        _break_event("opened", 1, known_at=before - timedelta(days=1)),
        _break_event("trued_up", 2, known_at=before - timedelta(hours=2)),
        _break_event("reopened", 3),
    ]
    message = alerts.reconcile_break_message(
        rows, book_id="main", session=_SESSION, max_age_sessions=5, opened_after=before
    )
    assert message is not None and "1:SEC_A:3" in message
