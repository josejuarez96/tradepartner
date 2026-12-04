"""Alerts: the `alerts` journal row first, then delivery (Phase 4 spec req 11; plan T57).

The `alerts` table is the source of truth. `Alerter.write` appends the row
**before** any delivery is attempted, so an alert exists even if every channel
fails, then delivers to each channel in `alerts.channels`, journaling one
`alert_deliveries` row per attempt. A channel failure never raises: it is a
failed delivery row, and the caller's status is whatever it was. The emitter
writes the alert before its exception propagates; the row runs in the caller's
transaction (`store.journal.append`), so the caller commits it, and must do so
before re-raising: channels are called before that commit, so a rollback would
leave a delivered alert with no row (and no dedupe record).

Kinds (`ALERT_KINDS`, pinned to the spec's list) and who emits them:

- `run_failed`, `halted`, `stale_data`, `kill_switch`, `reconciliation`,
  `rejection_cap`, `skip_cap`, `missed_run`, `missed_rebalance`, `drawdown`,
  `unspent_cash`: the tracking run and the risk-gated wrapper (T60 to T63f).
  Run-scoped: one alert per (kind, run), `alerts.session` = the run's S.
  `run_failed` alone may also have no run (`RUNLESS_KINDS`, owner decision on
  #1440 Q2, 2026-10-10): a `ClockError` or store error before the run row
  exists; that one is deduped on (book, kind, session) like `locked`, among the
  run-less rows only, so a run's own `run_failed` never hides it.
- `lot_ledger`: the tracking run (T63), when the lot ledger cannot be rebuilt
  (`execution.outcomes`); added 2026-10-01 by the owner's answer to #366 Q5.
  Run-scoped.
- `stale_mark`: the tracking run's mark step, when a tradable held name with no S-1
  bar was marked at its last close (#1763, owner decision; bounded by the frozen
  `paper.max_stale_mark_sessions`). Run-scoped; one alert per run naming every such
  name, a distinct kind so it never shadows the run's own `stale_data`.
- `missing_candidate_bar`: the tracking run's plan step, when a universe candidate had
  no T_0 bar and was excluded as `excluded_no_t0_bar` (#1997, owner decision). The run
  goes on; run-scoped, one alert per run naming every such name. Not `stale_data`: that
  halts the run on a bad held-name or benchmark read.
- `skipped`: the risk-gated wrapper's `execute` (T202), one per run naming each
  name skipped (an allowlisted per-name refusal or a phase-time skip) and its
  reason. Run-scoped.
- `pending_unresolved`: the risk-gated wrapper's acknowledgement poll (T202b), when
  the run's one order is still unacknowledged at `paper.accept_wait_max_seconds`;
  the message names its `client_order_id`. Run-scoped.
- `reconcile_break`: the tracking run (paper spec amendment 2026-10-26, #2266,
  item 12; plan T284), once per run, naming every open break opened since the
  window's previous run finished (so a break first seen by `paper reconcile`,
  which alerts nothing, is named by the next run) and every aged one (older than
  the frozen `risk.break_max_age_sessions`, so it repeats each run), with its id,
  kinds, name, size, age and the `paper true-up` line (`reconcile_break_message`).
  Run-scoped. `break_age` and `is_aged` are the one age rule the owner's queue
  and the shakedown also read.
- `locked`, `no_window`: the run's entry (T63), before any run row exists.
  No run id; one alert per (book, kind, session), `session` being the calendar
  session containing the instant, or the next one on a non-session day (the
  caller's), and the book the caller's (`alerts.book_id`, schema version 19,
  ADR 0017 B.6; `main` unless given), so one book's `locked` never hides
  another's.
- `pick_guard`: a pick book's guard (#3940): an engage (drawdown, hard loss, failed
  run, reconcile break), a manual stop, a resume, a liquidation skipped at its
  attempt cap and a liquidation a real run plans to send. No run and never deduped
  (`EVENT_KINDS`): each guard row is one event, so a second engage on the same day
  alerts again. Written through `raise_alert`, which never raises.
- `kill_switch_write_failed`: the halt path when the `kill_switch` row itself
  could not be written, so the store cannot be trusted. It never touches the
  store: `deliver_without_store` sends it through the other channels only and
  returns the outcomes instead of journaling them.

Channels: `store` (always; its delivery row records that the alert is in the
table), `macos` (an `osascript` notification), `email` (SMTP to `ALERT_EMAIL_TO`
from the `ALERT_SMTP_*` settings, over STARTTLS; each attempt bounded by
`alerts.delivery_timeout_seconds`; skipped, as a failed row saying
so, unless all four are set). `ALERT_SMTP_HOST` may carry a port
(`smtp.example.com:587`; 587, submission, when it has none); the port is split
off here, because `smtplib` verifies the certificate against the host string it
was given (#394). The sender is `ALERT_EMAIL_FROM` when set, else the SMTP login
(a relay whose login is not a mailbox needs it, #404). Once the message is sent,
the delivery counts as made even if the server answers QUIT badly (#403). No
secret value is ever logged or journaled (see "Secrets" below).

The clock stamps `at`, `known_at` and `ingested_at` (converted to UTC); the
tracking run hands its alerter the risk gate's checked reading
(`RiskGatedBroker.read_clock`, owner decision on #1440 Q1, 2026-10-10). On the
halt path after a `ClockError` the caller passes `clock_fault=True`: the clock
is never read and every row is stamped with `store.db.utc_now()` (spec
Definitions). If the clock raises or returns a naive value anyway, the stamp
falls back the same way: the alert for a clock fault must still be written.
Whenever the alert row is so stamped by the raw clock, its message (as stored
and as sent) ends with `RAW_CLOCK_NOTE` and the reason (#1440 Q1).

Secrets: every `SecretStr` value in `Settings` (the Alpaca keys and the
`ALERT_*` values, as `config.secret_values` lists them: stripped, blanks left
out, #417) is masked in the alert message before it is journaled or sent,
and in every delivery error, whatever its case or repr escaping, since an
emitter may pass an exception's text. A failed `osascript` records its stderr,
which carries the cause, masked the same way (#402). SMTP uses STARTTLS with a verifying
context (certificate and hostname) before any credential is sent.
"""

from __future__ import annotations

import json
import re
import smtplib
import ssl
import subprocess
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import duckdb

from tradepartner.calendar import all_sessions
from tradepartner.config import Settings, secret_values
from tradepartner.store import journal
from tradepartner.store.db import open_for_write, utc_now
from tradepartner.store.journal import AlertDeliveryRow, AlertRow, ReconcileBreakRow
from tradepartner.store.schema import DEFAULT_BOOK_ID, OPEN_BREAK_EVENTS

__all__ = [
    "ALERT_KINDS",
    "EVENT_KINDS",
    "NON_STORE_KINDS",
    "RAW_CLOCK_NOTE",
    "RUNLESS_KINDS",
    "SESSION_SCOPED_KINDS",
    "STORE_FALLBACK_KINDS",
    "Alerter",
    "Delivery",
    "break_age",
    "break_alert_cut",
    "break_kinds",
    "is_aged",
    "latest_open_breaks",
    "raise_alert",
    "reconcile_break_message",
    "true_up_command",
]

#: Every alert kind, exactly the spec's req 11 list (pinned by a test).
ALERT_KINDS: tuple[str, ...] = (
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
    "lot_ledger",
    "stale_mark",
    "missing_candidate_bar",
    "skipped",
    "pending_unresolved",
    "reconcile_break",
    "pick_guard",
)
#: Kinds with no run, deduped on (kind, session).
SESSION_SCOPED_KINDS: tuple[str, ...] = ("locked", "no_window")
#: Kinds that never touch the store.
NON_STORE_KINDS: tuple[str, ...] = ("kill_switch_write_failed",)
#: Run-scoped kinds that may also come with no run (before the run row exists,
#: #1440 Q2), then deduped on (book, kind, session) among the run-less rows.
RUNLESS_KINDS: tuple[str, ...] = ("run_failed",)
#: Kinds with no run that are never deduped: one alert per event (#3940).
EVENT_KINDS: tuple[str, ...] = ("pick_guard",)
#: Kinds `raise_alert` may deliver through the non-store channels when the store
#: write failed (busy, missing or not migrated), so the owner still hears of it.
STORE_FALLBACK_KINDS: tuple[str, ...] = ("pick_guard", "run_failed")
#: Appended to the message of an alert stamped by the raw clock (#1440 Q1).
RAW_CLOCK_NOTE = "alert stamped by the raw clock"

_MASK = "***"
#: The SMTP submission port, used when `ALERT_SMTP_HOST` names none.
_SUBMISSION_PORT = 587
_MAX_PORT = 65535


def break_age(first_seen_session: date, session: date) -> int:
    """A break's age at `session` (#2266 item 4): the XNYS sessions from its
    `first_seen_session` through `session`, both counted, so a break first seen
    on S is 1 session old on S; 0 when `session` is before it."""
    if session < first_seen_session:
        return 0
    sessions = all_sessions()
    return bisect_right(sessions, session) - bisect_left(sessions, first_seen_session)


def is_aged(event: ReconcileBreakRow, session: date, max_age_sessions: int) -> bool:
    """Whether an open break is **aged** at `session` (#2266 item 5): older than
    the frozen `risk.break_max_age_sessions`. A closed break is never aged."""
    if event.event not in OPEN_BREAK_EVENTS:
        return False
    return break_age(event.first_seen_session, session) > max_age_sessions


def latest_open_breaks(events: Iterable[ReconcileBreakRow]) -> list[ReconcileBreakRow]:
    """Each open break's latest event, read in write order (`event_id`, then the
    order given), listed in the write order of that latest event."""
    rows = sorted(enumerate(events), key=lambda pair: (pair[1].event_id or 0, pair[0]))
    latest: dict[str, ReconcileBreakRow] = {}
    for _, event in rows:
        latest.pop(event.break_id, None)
        latest[event.break_id] = event
    return [e for e in latest.values() if e.event in OPEN_BREAK_EVENTS]


def break_kinds(event: ReconcileBreakRow) -> tuple[str, ...]:
    """The sorted part kinds an event lists in `parts_json` (`unreadable` when the
    JSON cannot be read: the break still shows)."""
    try:
        parts = json.loads(event.parts_json)
        kinds = {str(p["kind"]) for p in parts}
    except (json.JSONDecodeError, TypeError, KeyError):
        return ("unreadable",)
    return tuple(sorted(kinds))


#: The run results written through the run's `_finish`, the only path that
#: writes a `reconcile_break` alert.
_ALERTED_RESULTS = frozenset({"ok", "skipped_kill_switch"})


def break_alert_cut(runs: Iterable[tuple[str | None, datetime]]) -> datetime | None:
    """`reconcile_break_message`'s `opened_after` from the window's earlier runs,
    each as (result status or None, finished_at): the latest `finished_at` of a
    run whose result went through `_finish` (`ok`, `skipped_kill_switch`). A
    halted, failed, stale or crashed run wrote no break alert, so a break it
    opened is still new to the next run. None when no such run exists."""
    return max((at for status, at in runs if status in _ALERTED_RESULTS), default=None)


def true_up_command(book_id: str, break_id: str) -> str:
    """The `paper true-up` line for one break, its reason left for the owner."""
    return f'tradepartner paper true-up --book {book_id} --break {break_id} --reason "<why>"'


def _size(event: ReconcileBreakRow) -> str:
    return "unpriced" if event.dollar_size is None else f"${event.dollar_size:,.2f}"


def reconcile_break_message(
    events: Iterable[ReconcileBreakRow],
    *,
    book_id: str,
    session: date,
    max_age_sessions: int,
    opened_after: datetime | None,
) -> str | None:
    """The run's `reconcile_break` message (#2266 item 12), or None when no break
    calls for one. It names every open break whose `opened` event is known after
    `opened_after` (the window's previous run's end; None names every open one)
    and every open break aged at `session`, each with its id, kinds, name, size,
    age and true-up line. A `reopened` event counts as an opening. Pure over the
    window's break events."""
    rows = list(events)
    # the latest `opened` or `reopened` (a reversed true-up) of each break
    opened_at = {e.break_id: e.known_at for e in rows if e.event in ("opened", "reopened")}
    named: list[str] = []
    for event in latest_open_breaks(rows):
        aged = is_aged(event, session, max_age_sessions)
        first = opened_at.get(event.break_id)
        new = opened_after is None or first is None or first > opened_after
        if not (aged or new):
            continue
        age = break_age(event.first_seen_session, session)
        named.append(
            f"{event.break_id} ({', '.join(break_kinds(event))}) on {event.name}, "
            f"{_size(event)}, {age} session(s) old"
            + (f", AGED past {max_age_sessions}" if aged else "")
            + ("" if event.material else ", immaterial")
            + f"; run: {true_up_command(book_id, event.break_id)}"
        )
    if not named:
        return None
    return f"{len(named)} reconciliation break(s) need you on {session.isoformat()}: " + " | ".join(
        named
    )


@dataclass(frozen=True)
class Delivery:
    """One delivery attempt's outcome: journaled as an `alert_deliveries` row by
    `write`, returned as is by `deliver_without_store`."""

    channel: str
    ok: bool
    error: str | None = None


class Alerter:
    """Writes alerts to the journal and delivers them (see the module docstring)."""

    def __init__(
        self,
        settings: Settings,
        conn: duckdb.DuckDBPyConnection,
        clock: Callable[[], datetime],
        *,
        runner: Callable[..., object] = subprocess.run,
        smtp: Callable[..., Any] = smtplib.SMTP,
    ) -> None:
        self._channels: tuple[str, ...] = tuple(settings.alerts.channels)
        self._settings = settings
        self._conn = conn
        self._clock = clock
        self._runner = runner
        self._smtp = smtp
        # Settings are fixed for the Alerter's life, so the masked forms are too.
        self._secret_forms = sorted(
            {form for secret in secret_values(settings) for form in (secret, repr(secret)[1:-1])},
            key=len,
            reverse=True,
        )

    def __repr__(self) -> str:
        return f"Alerter(channels={self._channels!r})"

    def write(
        self,
        kind: str,
        run_id: int | None,
        session: date,
        message: str,
        *,
        clock_fault: bool = False,
        book_id: str = DEFAULT_BOOK_ID,
    ) -> int:
        """Append the alert (unless its dedupe key already has one) and deliver it;
        return its `alert_id`, the existing one for a duplicate, which is not
        delivered again. Raises `ValueError` for an unknown kind, a
        `kill_switch_write_failed` (use `deliver_without_store`), a run-scoped kind
        without a run or a session-scoped kind with one; store errors propagate
        (the caller then falls back to `deliver_without_store`). Never raises for
        a delivery failure. `clock_fault=True` (the halt path after a
        `ClockError`) stamps every row with `store.db.utc_now()` and never reads
        the clock, which may be returning implausible but well-formed values.
        `book_id` is journaled on the row and, for a session-scoped kind, is part
        of its dedupe key (`ValueError` outside the book token grammar)."""
        _check_kind(kind)
        journal.check_book_id(book_id)
        if kind in NON_STORE_KINDS:
            raise ValueError(f"{kind} never touches the store: use deliver_without_store")
        if kind in SESSION_SCOPED_KINDS and run_id is not None:
            raise ValueError(f"{kind} has no run; got run {run_id}")
        if kind in EVENT_KINDS and run_id is not None:
            raise ValueError(f"{kind} has no run; got run {run_id}")
        if kind not in (*SESSION_SCOPED_KINDS, *RUNLESS_KINDS, *EVENT_KINDS) and run_id is None:
            raise ValueError(f"{kind} is run-scoped and needs a run id")
        message = self._scrub(message)
        existing = None if kind in EVENT_KINDS else self._existing(kind, run_id, session, book_id)
        if existing is not None:
            return existing
        now, raw = self._stamp(clock_fault)
        if raw is not None:
            message = f"{message}; {RAW_CLOCK_NOTE} ({raw})"
        alert_id = journal.append(
            self._conn,
            AlertRow(
                run_id=run_id,
                session=session,
                kind=kind,
                message=message,
                at=now,
                book_id=book_id,
                known_at=now,
                ingested_at=now,
            ),
        )
        assert alert_id is not None
        for channel in self._channels:
            if channel == "store":
                outcome = Delivery("store", True)
            else:
                outcome = self._deliver(channel, kind, message)
            stamp, _ = self._stamp(clock_fault)
            journal.append(
                self._conn,
                AlertDeliveryRow(
                    alert_id=alert_id,
                    channel=outcome.channel,
                    at=stamp,
                    ok=outcome.ok,
                    error=outcome.error,
                    known_at=stamp,
                    ingested_at=stamp,
                ),
            )
        return alert_id

    def deliver_without_store(self, kind: str, message: str) -> list[Delivery]:
        """Deliver a `kill_switch_write_failed` alert (or, from `raise_alert` after its
        store write failed, a `STORE_FALLBACK_KINDS` one) through every channel but
        `store`, writing nothing to the store, and return the outcomes. Never raises
        for a delivery failure; `ValueError` for any other kind."""
        _check_kind(kind)
        if kind not in (*NON_STORE_KINDS, *STORE_FALLBACK_KINDS):
            raise ValueError(
                f"only {(*NON_STORE_KINDS, *STORE_FALLBACK_KINDS)} bypass the store; got {kind}"
            )
        message = self._scrub(message)
        return [self._deliver(c, kind, message) for c in self._channels if c != "store"]

    # --- internals ---------------------------------------------------------------------

    def _existing(self, kind: str, run_id: int | None, session: date, book_id: str) -> int | None:
        if run_id is None:
            rows = journal.alerts_for(self._conn, kind=kind, session=session, book_id=book_id)
            runless = [row for row in rows if row.run_id is None]
            return runless[0].alert_id if runless else None
        journal.require_journal(self._conn)
        row = self._conn.execute(
            "SELECT MIN(alert_id) FROM alerts WHERE kind = ? AND run_id = ?", [kind, run_id]
        ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def _stamp(self, clock_fault: bool) -> tuple[datetime, str | None]:
        """The clock's reading in UTC and None, or `utc_now()` and why the raw
        clock stamped it (a fault the caller named, or a clock that raised or
        returned no tz-aware datetime)."""
        if clock_fault:
            return utc_now(), "clock fault"
        try:
            now = self._clock()
        except Exception as exc:
            return utc_now(), f"clock raised {type(exc).__name__}"
        if not isinstance(now, datetime) or now.utcoffset() is None:
            return utc_now(), "clock returned no tz-aware datetime"
        return now.astimezone(UTC), None

    def _deliver(self, channel: str, kind: str, message: str) -> Delivery:
        try:
            if channel == "macos":
                self._macos(kind, message)
            elif channel == "email":
                if not self._email_configured():
                    return Delivery(channel, False, "email channel not configured (ALERT_* unset)")
                self._email(kind, message)
            else:
                return Delivery(channel, False, f"unknown channel {channel!r}")
        except Exception as exc:
            return Delivery(channel, False, self._scrub(_describe(exc)))
        return Delivery(channel, True)

    def _macos(self, kind: str, message: str) -> None:
        script = (
            f"display notification {_applescript(message)} "
            f"with title {_applescript(f'TradePartner: {kind}')}"
        )
        self._runner(
            ["osascript", "-e", script],
            check=True,
            capture_output=True,
            timeout=self._settings.alerts.delivery_timeout_seconds,
        )

    def _email_configured(self) -> bool:
        s = self._settings
        return all((s.alert_smtp_host, s.alert_smtp_user, s.alert_smtp_password, s.alert_email_to))

    def _email(self, kind: str, message: str) -> None:
        s = self._settings
        assert s.alert_smtp_host and s.alert_smtp_user and s.alert_smtp_password
        assert s.alert_email_to
        host, port = _smtp_address(s.alert_smtp_host)
        user = s.alert_smtp_user.get_secret_value()
        sender = s.alert_email_from.get_secret_value() if s.alert_email_from else user
        email = EmailMessage()
        email["Subject"] = f"TradePartner alert: {kind}"
        email["From"] = sender
        email["To"] = s.alert_email_to.get_secret_value()
        email.set_content(message)
        client = self._smtp(host, port, timeout=self._settings.alerts.delivery_timeout_seconds)
        try:
            client.starttls(context=ssl.create_default_context())
            client.login(user, s.alert_smtp_password.get_secret_value())
            client.send_message(email)
        finally:
            # The message is the server's once `send_message` returns: a bad QUIT
            # reply must not turn it into a failed delivery, nor mask a send error.
            try:
                client.quit()
            except Exception:
                client.close()

    def _scrub(self, text: str) -> str:
        """`text` with every secret masked, in any case and in its repr-escaped form."""
        for form in self._secret_forms:
            text = re.sub(re.escape(form), _MASK, text, flags=re.IGNORECASE)
        return text


def raise_alert(
    settings: Settings,
    kind: str,
    message: str,
    *,
    session: date,
    book_id: str,
    clock: Callable[[], datetime],
    store_wait_seconds: int,
) -> str:
    """Write one run-less alert (`STORE_FALLBACK_KINDS`) and deliver it; never raises
    (#3940). The store write waits at most `store_wait_seconds` for the write lock, so a
    busy store never holds up the caller's guard action for long; when the store is
    missing, busy or not migrated, the alert still goes through every non-store channel
    (`deliver_without_store`). Returns one line saying what happened, for the caller's
    log or output: `stored`, `delivered without the store (...)` or `not delivered (...)`."""
    try:
        if kind not in STORE_FALLBACK_KINDS:
            raise ValueError(f"raise_alert takes {STORE_FALLBACK_KINDS}; got {kind!r}")
        reason = "no store file"
        if Path(settings.store.path).exists():  # never create an empty store for an alert
            store = settings.store.model_copy(update={"lock_retry_seconds": store_wait_seconds})
            scoped = settings.model_copy(update={"store": store})
            try:
                with open_for_write(scoped) as conn:
                    Alerter(settings, conn, clock).write(
                        kind, None, session, message, book_id=book_id
                    )
                return "stored"
            except Exception as exc:  # busy, not migrated: the other channels still carry it
                reason = f"store write failed: {type(exc).__name__}"
        with duckdb.connect(":memory:") as scratch:  # the fallback path writes nothing
            outcomes = Alerter(settings, scratch, clock).deliver_without_store(kind, message)
        sent = [d.channel for d in outcomes if d.ok]
        if sent:
            return f"delivered without the store ({reason}) via {', '.join(sent)}"
        return f"not delivered ({reason}; no other channel took it)"
    except Exception as exc:  # an alert must never stop the caller
        return f"not delivered ({type(exc).__name__})"


def _check_kind(kind: str) -> None:
    if kind not in ALERT_KINDS:
        raise ValueError(f"unknown alert kind {kind!r}; expected one of {ALERT_KINDS}")


def _smtp_address(setting: str) -> tuple[str, int]:
    """`ALERT_SMTP_HOST` as (host, port): `host` or `host:port`, the port 587 when
    absent. `ValueError` (a failed delivery) for an empty host or a bad port."""
    host, sep, port_text = setting.strip().rpartition(":")
    if not sep:
        host, port_text = port_text, str(_SUBMISSION_PORT)
    host, port_text = host.strip(), port_text.strip()
    if not host or not port_text.isdigit() or not 0 < int(port_text) <= _MAX_PORT:
        raise ValueError("ALERT_SMTP_HOST must be host or host:port with a port in 1..65535")
    return host, int(port_text)


def _describe(exc: Exception) -> str:
    """An exception as a delivery error: its type and text, plus a failed
    subprocess's stderr, which `CalledProcessError`'s text leaves out (#402).
    The caller scrubs it."""
    text = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
        stderr = exc.stderr
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        text = f"{text} stderr: {str(stderr).strip()}"
    return text


def _applescript(text: str) -> str:
    """`text` as an AppleScript string literal."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
