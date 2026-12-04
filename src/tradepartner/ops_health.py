"""The operations half of `health --check` (#3940): what the scheduled jobs and the pick
books' guards say, beside the data rules in `health.py`.

Three rules, each a `check_failures` name:

- `open_alerts`: an alert stamped (`at` and `known_at`) in the last `health.open_alert_days`
  days that no `shakedown_note` decision names (`tradepartner decision shakedown-note --alert
  <id> --reason ...` acknowledges one), kinds in `health.open_alert_ignore_kinds` aside. 0
  days turns the rule off.
- `nightly_not_ok`: the last `discovery nightly` (its `discovery_nightly.json`) FAILED or
  needs ATTENTION, cannot be read, or is older than `DISCOVERY_MAX_NIGHTLY_AGE_DAYS`. A
  nightly that never ran is a line, not a failure (a store without the discovery jobs).
- `pick_switch_engaged`: a pick book's kill switch is engaged (any cause, a crashed run
  included), or its guard record does not verify.

Reads only: the store connection the caller opened read-only, the state file and the guard
records. Every alert read is as known at `t`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import duckdb

from tradepartner.config import Settings
from tradepartner.discovery.nightly import NEW_YORK, STATE_NAME, DiscoveryConfig, store_folder
from tradepartner.execution import shakedown
from tradepartner.picks import guard
from tradepartner.picks.commands import picks_dir
from tradepartner.picks.rules import PicksConfig

OPEN_ALERTS = "open_alerts"
NIGHTLY_NOT_OK = "nightly_not_ok"
PICK_SWITCH_ENGAGED = "pick_switch_engaged"
#: How many open alerts the report names one by one.
_LISTED = 10


@dataclass(frozen=True)
class OpsHealth:
    """The failing operations rules and one line per finding."""

    failures: tuple[str, ...]
    lines: tuple[str, ...]


def open_alerts(
    conn: duckdb.DuckDBPyConnection, t: datetime, s: Settings
) -> list[tuple[int, str, str, datetime, str]]:
    """(alert_id, kind, book_id, at, message) of each unacknowledged alert in the window,
    oldest first; none when the rule is off or the store has no alerts table."""
    days = s.health.open_alert_days
    if days == 0 or not _has_table(conn, "alerts"):
        return []
    noted = shakedown._noted_alerts(conn, t) if _has_table(conn, "owner_decisions") else set()
    rows = conn.execute(
        'SELECT alert_id, kind, book_id, "at", message FROM alerts '
        'WHERE "at" > ? AND "at" <= ? AND known_at <= ? '
        "AND kind NOT IN (SELECT unnest(?::VARCHAR[])) ORDER BY alert_id",
        [t - timedelta(days=days), t, t, list(s.health.open_alert_ignore_kinds)],
    ).fetchall()
    return [
        (int(r[0]), str(r[1]), str(r[2]), r[3], str(r[4])) for r in rows if int(r[0]) not in noted
    ]


def nightly_line(s: Settings, t: datetime) -> tuple[bool, str]:
    """(ok, line) for the last nightly's recorded outcome."""
    path = store_folder(s) / "data" / STATE_NAME
    if not path.is_file():
        return True, "discovery nightly: never ran"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        session = date.fromisoformat(state["session"])
        failed = [str(x) for x in state["failed"]]
        attention = [str(x) for x in state.get("attention", [])]
        max_age = DiscoveryConfig().max_nightly_age_days
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return False, f"discovery nightly: state file unreadable ({type(exc).__name__})"
    if failed:
        return False, f"discovery nightly {session} FAILED ({', '.join(failed)})"
    if attention:
        return False, f"discovery nightly {session} ATTENTION ({', '.join(attention)})"
    age = (t.astimezone(NEW_YORK).date() - session).days
    if age > max_age:
        return False, f"discovery nightly {session} is {age} days old (limit {max_age})"
    return True, f"discovery nightly {session} ok"


def switch_lines(s: Settings) -> list[tuple[bool, str]]:
    """(ok, line) per pick book: its switch, or why it cannot be read."""
    out: list[tuple[bool, str]] = []
    try:
        picks = PicksConfig()
        books = list(picks.books)
    except Exception as exc:  # a bad PICKS_* value: the books cannot be checked
        return [(False, f"pick books: config unreadable ({type(exc).__name__})")]
    for book in books:
        try:
            directory = picks_dir(s, picks.select(book))
            state = guard.derive(guard.rows(directory, book), guard.GuardConfig())
        except Exception as exc:  # a record that does not verify is a finding, not a crash
            out.append((False, f"pick book {book}: guard unreadable ({exc})"))
            continue
        if state.engaged:
            out.append((False, f"pick book {book}: {guard.explain(state)}"))
        else:
            out.append((True, f"pick book {book}: switch open"))
    return out


def ops_health(conn: duckdb.DuckDBPyConnection, t: datetime, s: Settings) -> OpsHealth:
    """The three rules at `t` (module docstring)."""
    failures: list[str] = []
    lines: list[str] = []
    alerts = open_alerts(conn, t, s)
    if alerts:
        failures.append(OPEN_ALERTS)
        lines.append(
            f"open alerts: {len(alerts)} in the last {s.health.open_alert_days} day(s) "
            "unacknowledged (acknowledge with `tradepartner decision shakedown-note "
            '--alert <id> --reason "..."`)'
        )
        for alert_id, kind, book, at, message in alerts[-_LISTED:]:
            lines.append(f"  alert {alert_id} {kind} [{book}] {at:%Y-%m-%d %H:%M}: {message[:200]}")
    elif s.health.open_alert_days:
        lines.append(f"open alerts: none in the last {s.health.open_alert_days} day(s)")
    ok, line = nightly_line(s, t)
    lines.append(line)
    if not ok:
        failures.append(NIGHTLY_NOT_OK)
    switches = switch_lines(s)
    lines += [line for _, line in switches]
    if not all(ok for ok, _ in switches):
        failures.append(PICK_SWITCH_ENGAGED)
    return OpsHealth(tuple(failures), tuple(lines))


def _has_table(conn: duckdb.DuckDBPyConnection, name: str) -> bool:
    row = conn.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [name]
    ).fetchone()
    return bool(row and row[0])
