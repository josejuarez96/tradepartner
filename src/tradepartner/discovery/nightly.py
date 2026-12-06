"""`tradepartner discovery nightly|status|ping` (#3784 section 3, engine PR 5).

`nightly` runs after the 18:30 ET ingest as a list of isolated steps: resolve each pick
book's prediction ledger (#3777), run every configured screen file for the latest session
through `discovery screen` (#3837), read each book's guard and last reconcile, and copy the
append-only JSONL records to
the backup folder (`records_backup.py`). A step that raises is caught, its failure is
alerted through `execution/alerts.py` (kind `run_failed`, no run, one alert per day and
step) and the remaining steps still run. A step that raises `StepAttention` ran but found
something the owner must act on (an engaged kill switch, #3940): it is ATTENTION, not ok, and
alerts nothing (the guard alerted when it engaged). The off-Mac heartbeat `discovery` is
pinged ok, and the command exits 0, only when every step passed. A rerun on the same day
writes no new record, backup file or alert. A book whose last reconcile carries a damaged
`fills.jsonl` (#3836) is an ATTENTION item on `status` and the nightly's output, naming the book.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from tradepartner import heartbeat
from tradepartner.calendar import is_session, last_completed_session
from tradepartner.cli_record import _configured_secrets, scrub_text
from tradepartner.config import Settings
from tradepartner.discovery import records_backup, screens
from tradepartner.discovery.commands import run_screen
from tradepartner.execution.alerts import raise_alert
from tradepartner.picks import guard, journal_cmd, reconcile
from tradepartner.picks import ledger_cmd as picks_ledger
from tradepartner.picks.commands import picks_dir
from tradepartner.picks.rules import PicksConfig, Refused
from tradepartner.store.db import StoreLockedError, open_read_only

NEW_YORK = ZoneInfo("America/New_York")
STATE_NAME = "discovery_nightly.json"
STREAK_NAME = "shadow_streak.json"
DEFAULT_SCREEN = "docs/research/screens/decline-63-seed.toml"
LEAD_SCREENS = ["docs/research/screens/f-14.toml", "docs/research/screens/f-15.toml"]


class DiscoveryConfig(BaseSettings):
    """Where the nightly job keeps its copy; from `DISCOVERY_*` env vars."""

    model_config = SettingsConfigDict(env_file=None, env_prefix="DISCOVERY_", extra="ignore")

    #: relative to the store's folder (or absolute)
    backup_dir: str = "backups/records"
    #: the record folders and files copied, relative to the store's folder
    discovery_dir: str = "discovery"
    explore_log: str = "exploration_log.jsonl"
    #: a nightly older than this many days makes `status` say ATTENTION
    max_nightly_age_days: int = Field(default=3, ge=1)
    #: how many straight nightly runs a book's shadow step must fail before it sends one
    #: `run_failed` alert (a success resets the count); #3957
    shadow_max_consecutive_failures: int = Field(default=3, ge=1)
    #: how long `discovery alert` waits for the store's write lock before it delivers
    #: through the other channels only (#3940)
    alert_store_wait_seconds: int = Field(default=30, ge=0, le=600)
    #: the screen files the nightly runs for the latest session (`discovery screen <file>`),
    #: relative to the working directory or absolute; empty runs none
    screens: list[str] = Field(default_factory=lambda: [DEFAULT_SCREEN, *LEAD_SCREENS])


class StepAttention(Exception):
    """A step ran but found something that needs the owner (#3940)."""


@dataclass(frozen=True)
class StepResult:
    """One step's outcome: `detail` is a short line, the failure text when not ok.
    `attention` marks a step that ran but needs the owner; it is never `ok`."""

    name: str
    ok: bool
    detail: str
    attention: bool = False


Step = tuple[str, Callable[[], str]]


def store_folder(s: Settings) -> Path:
    """The folder that holds the store and, beside it, every record."""
    return Path(s.store.path).parent


def _session_date(now: datetime) -> date:
    return now.astimezone(NEW_YORK).date()


def _alert_token(name: str) -> str:
    return "discovery" + "".join(c for c in name if c.isalnum())


def alert_failure(s: Settings, clock: Callable[[], datetime], step: str, message: str) -> bool:
    """Journal and deliver one `run_failed` alert for the step (deduplicated per day and
    step by the store). Returns False when no channel delivered it."""
    try:
        wait = DiscoveryConfig().alert_store_wait_seconds
    except Exception:
        wait = 0
    result = raise_alert(
        s,
        "run_failed",
        f"discovery nightly step {step} failed: {message}",
        session=_session_date(clock()),
        book_id=_alert_token(step),
        clock=clock,
        store_wait_seconds=wait,
    )
    return not result.startswith("not delivered")


def alert_job(s: Settings, clock: Callable[[], datetime], job: str, book: str, message: str) -> str:
    """`discovery alert`: one `run_failed` alert for a scheduled job's failed run (#3940;
    the desk runner calls it on any non-zero exit). Book token `<job><book>`, so one alert
    per job, book and day. Never raises; returns what happened (`raise_alert`)."""
    token = "".join(c for c in f"{job}{book}" if c.isalnum()) or "job"
    try:
        wait = DiscoveryConfig().alert_store_wait_seconds
    except Exception:  # a bad DISCOVERY_* value must not lose the alert
        wait = 0
    text = f"{job} run failed{f' (book {book})' if book else ''}: {message.strip()}"
    return raise_alert(
        s,
        "run_failed",
        text[:2000],
        session=_session_date(clock()),
        book_id=token,
        clock=clock,
        store_wait_seconds=wait,
    )


def run_steps(
    steps: Sequence[Step],
    *,
    on_failure: Callable[[str, str], None],
    out: Callable[[str], None],
) -> list[StepResult]:
    """Run every step; one raising never stops the rest."""
    results: list[StepResult] = []
    for name, fn in steps:
        try:
            detail = fn()
            results.append(StepResult(name, True, detail))
            out(f"ok   {name}: {detail}")
        except StepAttention as exc:
            text = str(exc) or type(exc).__name__
            results.append(StepResult(name, False, text, attention=True))
            out(f"ATTN {name}: {text}")
        except Exception as exc:
            text = str(exc) or type(exc).__name__
            results.append(StepResult(name, False, text))
            out(f"FAIL {name}: {text}")
            on_failure(name, text)
    return results


def _resolve_step(s: Settings, clock: Callable[[], datetime], book: str) -> str:
    lines: list[str] = []
    picks_ledger.resolve_book(settings=lambda: s, clock=clock, out=lines.append, book=book)
    return lines[-1] if lines else "nothing to resolve"


def _screens_step(s: Settings, clock: Callable[[], datetime], files: Sequence[str]) -> str:
    """Run every configured screen file for the latest completed session through the
    `discovery screen` path (recorded, forward). A screen that cannot run is named and fails
    the step; the screens after it still run. A night with no prices landed records nothing
    and reports skipped, as the stub did before the first ingest fills the store."""
    if not Path(s.store.path).exists():
        return "skipped: no store yet"
    if not files:
        return "no screen configured"
    now = clock()
    day = last_completed_session(now)
    with open_read_only(s) as conn:
        have, _before = screens.bar_coverage(conn, day, now)
    if have == 0:
        # nothing to screen: every screen would be refused, so none is tried
        return f"skipped: no prices landed for {day}"
    problems: list[str] = []
    for name in files:
        try:
            run_screen(s, clock, Path(name), None, save=True)
        except Refused as exc:
            problems.append(f"{name}: {exc}")
        except (OSError, duckdb.Error, StoreLockedError) as exc:  # busy: the rest still run
            problems.append(f"{name}: {type(exc).__name__}: {exc}")
    if problems:
        raise RuntimeError(
            f"{len(problems)} of {len(files)} screen(s) failed for {day}: " + "; ".join(problems)
        )
    return f"{len(files)} screen(s) ok for {day}"


def _guard_step(s: Settings, book: str) -> str:
    """The book's switch and reconcile line; raises on a reconcile break or a torn fills
    store (the latter needs a hand: it stops attribution's fills, so the nightly alerts),
    and `StepAttention` when the switch is engaged and nothing else is wrong (#3940)."""
    torn = reconcile.fills_file_problem(picks_dir(s, PicksConfig().select(book)), book)
    try:
        line = _guard_line(s, book)
    except RuntimeError as exc:
        raise RuntimeError(f"{exc}; {book}: {torn}" if torn else str(exc)) from None
    if torn:
        raise RuntimeError(f"{line}; {book}: {torn}")
    if _engaged(s, book):
        raise StepAttention(line)
    return line


def _engaged(s: Settings, book: str) -> bool:
    directory = picks_dir(s, PicksConfig().select(book))
    return guard.derive(guard.rows(directory, book), guard.GuardConfig()).engaged


def _guard_line(s: Settings, book: str) -> str:
    cfg = PicksConfig().select(book)
    directory = picks_dir(s, cfg)
    state = guard.derive(guard.rows(directory, book), guard.GuardConfig())
    last = reconcile.last_result(directory, book)
    switch = guard.explain(state) if state.engaged else "switch open"
    capped = guard.capped_symbols(guard.rows(directory, book))
    note = (
        f"ATTENTION liquidation skipped for {', '.join(capped)} (attempt cap; check by hand); "
        if capped
        else ""
    )
    if last is None:
        if capped:
            raise RuntimeError(f"{book}: {note}{switch}, reconcile never")
        return f"{book}: {switch}, reconcile never"
    if not last["ok"]:
        raw = last["breaks"]
        n = len(raw) if isinstance(raw, list) else 0
        raise RuntimeError(f"{book}: {note}last reconcile {last['at']} has {n} break(s); {switch}")
    if capped:
        raise RuntimeError(f"{book}: {note}{switch}, reconcile ok {last['at']}")
    return f"{book}: {switch}, reconcile ok {last['at']}"


def fills_attention(s: Settings) -> list[str]:
    """One line per book whose fills.jsonl is damaged (#3836) and nothing is appended to it
    until a person repairs it: the last reconcile's `fills_store` key, which is written even
    when the reconcile itself is ok. A file that is torn now but whose last reconcile predates
    the tear is the guard step's line (it raises the store's own problem), so it is not named
    twice."""
    found: list[str] = []
    for book in PicksConfig().books:
        directory = picks_dir(s, PicksConfig().select(book))
        try:
            last = reconcile.last_result(directory, book)
        except (OSError, ValueError):  # an unreadable reconcile is the guard's finding
            continue
        torn = reconcile.fills_file_problem(directory, book)
        recorded = str(last["fills_store"]) if last and last.get("fills_store") else ""
        if recorded:
            problem = recorded
        elif torn and last is not None and last["ok"]:
            problem = torn
        else:
            # a tear the last reconcile predates is the guard step's line (it raises it)
            continue
        if problem:
            found.append(f"ATTENTION {book}: {problem}")
    return found


def record_sources(s: Settings, dcfg: DiscoveryConfig) -> list[str]:
    """What the backup copies, relative to the store folder: every book's records folder,
    the discovery folder and the exploration log."""
    sources: list[str] = []
    for name in PicksConfig().books:
        data_dir = PicksConfig().select(name).data_dir
        if Path(data_dir).is_absolute():
            raise RuntimeError(f"book {name}: an absolute data_dir cannot be backed up")
        sources.append(data_dir)
    sources += [dcfg.discovery_dir, dcfg.explore_log]
    return list(dict.fromkeys(sources))


def desk_sources() -> list[str]:
    """The desk's folders, relative to the store folder: `<checkout>/data/picks/<book>`
    (drafts, final pick files, journals, sealed archives), a second home beside the code's
    own `data/picks` records (two locations; unifying them is a separate owner decision)."""
    out: list[str] = []
    for name in PicksConfig().books:
        sub = PicksConfig().select(name).profile.subdir
        if ".." in Path(sub).parts or Path(sub).is_absolute():
            raise RuntimeError(f"book {name}: subdir {sub!r} must stay inside the picks folder")
        out.append(f"picks/{sub}".rstrip("/"))
    return list(dict.fromkeys(out))


def backup_dir(s: Settings, dcfg: DiscoveryConfig) -> Path:
    """The backup folder (absolute as given, else beside the store)."""
    p = Path(dcfg.backup_dir)
    return p if p.is_absolute() else store_folder(s) / p


def _backup_step(s: Settings, clock: Callable[[], datetime], dcfg: DiscoveryConfig) -> str:
    result = records_backup.backup_records(
        store_folder(s), record_sources(s, dcfg), backup_dir(s, dcfg), now=clock(),
        mirror=desk_sources(),
    )  # fmt: skip
    if not result.ok:
        raise RuntimeError("; ".join(result.refused))
    note = ""
    if result.skipped:
        note += f"; {len(result.skipped)} unsealed archive run(s) skipped"
    if not (store_folder(s) / "picks").is_dir():
        where = store_folder(s) / "picks"
        note += f"; WARNING no desk folder at {where} (is data/picks beside the store?)"
    return f"{result.files} file(s) held, {len(result.copied)} copied now{note}"


def _shadow_streak_path(s: Settings) -> Path:
    return store_folder(s) / "data" / STREAK_NAME


def _read_streak(s: Settings) -> dict[str, dict[str, object]]:
    """The straight-failure count and last session per book's shadow step; an unreadable
    file reads as none."""
    path = _shadow_streak_path(s)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def _write_streak(s: Settings, counts: dict[str, dict[str, object]]) -> None:
    path = _shadow_streak_path(s)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(counts, sort_keys=True) + "\n", encoding="utf-8")


def _note_shadow(
    s: Settings,
    clock: Callable[[], datetime],
    book: str,
    ok: bool,
    detail: str,
    dcfg: DiscoveryConfig | None = None,
) -> str:
    """Record the shadow step's outcome for `book` and alert once when its straight
    failures reach `DiscoveryConfig.shadow_max_consecutive_failures`. A success resets the
    count; a second run on the same nightly session does not count twice, so the alert fires
    once per streak. Returns the step's line."""
    counts = _read_streak(s)
    dcfg = dcfg or DiscoveryConfig()
    session = _session_date(clock()).isoformat()
    prev = counts.get(book)
    if ok:
        if prev is not None:
            counts.pop(book, None)
            with contextlib.suppress(OSError):
                _write_streak(s, counts)
        return detail
    try:
        streak = 1 if prev is None else max(1, int(str(prev["count"])))
    except (KeyError, ValueError):
        prev, streak = None, 1  # a damaged entry starts the streak again
    alerted = prev is not None and bool(prev.get("alerted"))
    if prev is not None and prev.get("session") != session:
        streak += 1  # a new nightly session on a still-failing step
    threshold = dcfg.shadow_max_consecutive_failures
    if streak >= threshold and not alerted:
        # Persist the marker before delivery: a later streak write failure cannot repeat it.
        counts[book] = {"count": streak, "session": session, "alerted": True}
        try:
            _write_streak(s, counts)
        except OSError:
            return detail
        alerted = alert_failure(
            s,
            clock,
            f"shadow {book}",
            f"{book}: shadow failed {streak} straight nightly run(s): {detail}",
        )
    counts[book] = {"count": streak, "session": session, "alerted": alerted}
    # a streak that cannot be stored must not fail the nightly either
    with contextlib.suppress(OSError):
        _write_streak(s, counts)
    return detail


def _shadow_step(
    s: Settings, clock: Callable[[], datetime], book: str, dcfg: DiscoveryConfig | None = None
) -> str:
    """The book's shadow management books (#3894): records only, so any failure, an import
    failure included, is one line and never a failed nightly. After
    `shadow_max_consecutive_failures` straight failures it sends one `run_failed` alert
    (#3957)."""
    try:
        from tradepartner.picks import shadow_cmd

        outcome = shadow_cmd.nightly_step_result(s, clock, book)
        detail, ok = outcome.detail, outcome.ok
    except Exception as exc:
        detail = f"{book}: shadow skipped ({type(exc).__name__})"
        ok = False
    return _note_shadow(s, clock, book, ok, detail, dcfg)


def default_steps(
    s: Settings, clock: Callable[[], datetime], dcfg: DiscoveryConfig | None = None
) -> list[Step]:
    """The nightly steps, in order."""
    dcfg = dcfg or DiscoveryConfig()
    books = list(PicksConfig().books)
    steps: list[Step] = [(f"resolve {b}", partial(_resolve_step, s, clock, b)) for b in books]
    steps.append(("screens", partial(_screens_step, s, clock, dcfg.screens)))
    steps += [(f"guard {b}", partial(_guard_step, s, b)) for b in books]
    steps += [(f"journal {b}", partial(journal_cmd.snapshot_step, s, clock, b)) for b in books]
    steps += [(f"shadow {b}", partial(_shadow_step, s, clock, b, dcfg)) for b in books]
    steps.append(("backup records", lambda: _backup_step(s, clock, dcfg)))
    return steps


def _write_state(s: Settings, session: date, failed: list[str], attention: list[str]) -> None:
    """The last nightly's outcome by day, rewritten only when it changes."""
    path = store_folder(s) / "data" / STATE_NAME
    body = {"session": session.isoformat(), "failed": failed, "attention": attention}
    if path.is_file():
        try:
            if json.loads(path.read_text(encoding="utf-8")) == body:
                return
        except ValueError:
            pass  # corrupt: rewritten below (the caller has alerted)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body) + "\n", encoding="utf-8")


def nightly(
    s: Settings,
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    *,
    steps: Sequence[Step] | None = None,
) -> list[StepResult]:
    """Run the nightly steps, alert each failure, ping the heartbeat, record the outcome."""
    secrets = _configured_secrets(s)

    def safe_out(line: str) -> None:
        out(scrub_text(line, secrets=secrets)[0])

    chosen = steps if steps is not None else default_steps(s, clock)

    def on_failure(name: str, text: str) -> None:
        if not alert_failure(s, clock, name, text):
            safe_out(f"alert for {name} could not be written; the heartbeat /fail is the signal")

    results = run_steps(chosen, on_failure=on_failure, out=safe_out)
    state_path = store_folder(s) / "data" / STATE_NAME
    try:
        if state_path.is_file():
            json.loads(state_path.read_text(encoding="utf-8"))
    except ValueError:
        on_failure("state file", "the last-nightly state file is unreadable; it is rewritten")
    for line in fills_attention(s):
        safe_out(line)
    failed = [r.name for r in results if not r.ok and not r.attention]
    attention = [r.name for r in results if r.attention]
    try:
        _write_state(s, _session_date(clock()), failed, attention)
    except OSError as exc:
        text = f"could not record the outcome: {type(exc).__name__}"
        results.append(StepResult("record outcome", False, text))
        failed.append("record outcome")
        safe_out(f"FAIL record outcome: {text}")
        on_failure("record outcome", text)
    heartbeat.ping(s, "discovery", ok=not failed and not attention)
    return results


def status_line(s: Settings, clock: Callable[[], datetime]) -> tuple[bool, str]:
    """One health line and whether it is healthy (reads only)."""
    dcfg = DiscoveryConfig()
    parts: list[str] = []
    healthy = True
    state_path = store_folder(s) / "data" / STATE_NAME
    today = _session_date(clock())
    if not state_path.is_file():
        healthy = False
        parts.append("nightly never ran")
    else:
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            age = (today - date.fromisoformat(state["session"])).days
            failed_steps = list(state["failed"])
            attention_steps = list(state.get("attention", []))
        except (ValueError, KeyError, TypeError, AttributeError):
            state, age, failed_steps, attention_steps = None, 0, [], []
            healthy = False
            parts.append("nightly state file unreadable")
        if state is None:
            pass
        elif failed_steps:
            healthy = False
            parts.append(f"nightly {state['session']} FAILED ({', '.join(failed_steps)})")
        elif attention_steps:
            healthy = False
            parts.append(f"nightly {state['session']} ATTENTION ({', '.join(attention_steps)})")
        elif age > dcfg.max_nightly_age_days:
            healthy = False
            parts.append(f"nightly {state['session']} is {age} days old")
        else:
            parts.append(f"nightly {state['session']} ok")
    attention = fills_attention(s)
    if attention:
        healthy = False
        parts += attention
    for book in PicksConfig().books:
        try:
            parts.append(_guard_step(s, book))
        except StepAttention as exc:  # an engaged switch is never healthy
            healthy = False
            parts.append(f"ATTENTION {exc}")
        except Exception as exc:  # a broken chain or a reconcile break is a finding, not a crash
            healthy = False
            parts.append(f"{book}: {exc}")
    try:
        held = len(records_backup.read_manifest(backup_dir(s, dcfg)))
    except (OSError, ValueError, AttributeError, TypeError):
        healthy = False
        parts.append("records backup manifest cannot be read")
    else:
        if held == 0:
            healthy = False
        parts.append(f"records backup {held} file(s)")
    return healthy, f"discovery {'OK' if healthy else 'ATTENTION'}: " + " | ".join(parts)


def is_trading_day(clock: Callable[[], datetime]) -> bool:
    """Whether today (US Eastern) is an XNYS session, by the trading calendar."""
    return is_session(_session_date(clock()))


JOBS: tuple[heartbeat.Job, ...] = ("discovery", "desk", "note")


def ping(s: Settings, job: str, *, ok: bool) -> bool:
    """Ping the named job's heartbeat (for the desk and note launchd jobs)."""
    for known in JOBS:
        if job == known:
            return heartbeat.ping(s, known, ok=ok)
    raise ValueError(f"unknown heartbeat job {job!r}")


__all__ = [
    "JOBS",
    "DiscoveryConfig",
    "StepAttention",
    "StepResult",
    "alert_failure",
    "alert_job",
    "default_steps",
    "fills_attention",
    "nightly",
    "ping",
    "run_steps",
    "status_line",
]
