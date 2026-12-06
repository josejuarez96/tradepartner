"""`tradepartner discovery screen ...` and `control-list` as plain functions (the CLI wires
them). Reads the store read-only; the only write is the screen record (append-only)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from tradepartner.calendar import last_completed_session
from tradepartner.config import Settings
from tradepartner.discovery import screens
from tradepartner.explore.engine import read_limit
from tradepartner.picks import record
from tradepartner.picks.rules import PicksConfig, Refused
from tradepartner.store.db import open_read_only


def _show(spec: screens.ScreenSpec, day: date, found: list[screens.Candidate]) -> str:
    avoid = spec.question.expected_sign == -1
    label = "avoid names" if avoid else "candidates"
    lines = [
        f"screen {spec.screen_id} on {day}: {len(found)} {label} "
        f"(spec {spec.sha256[:12]}, rank {spec.rank.by} {spec.rank.order}, top_n {spec.top_n})"
    ]
    for c in found:
        v = "n/a" if c.rank_value is None else f"{c.rank_value:.4g}"
        mark = "*" if not avoid and c.position <= spec.top_n else " "
        lines.append(f" {mark}{c.position:>3} {c.ticker:<8} {v}")
    if not avoid:
        lines.append("(* = the control book's names)")
    return "\n".join(lines)


def run_screen(
    settings: Settings, clock: Callable[[], datetime], file: Path, as_of: date | None, *, save: bool
) -> str:
    """Evaluate the screen file for the latest completed session (or `as_of`, read-only) and,
    with `save`, record the list. Raises `Refused` for anything that cannot be honoured."""
    now = clock()
    path = screens.screens_path(settings.store.path)
    if not Path(settings.store.path).exists():
        raise Refused(f"no store at {settings.store.path}")
    try:
        spec = screens.load_screen(file)
        day = as_of or last_completed_session(now)
        if save and day != last_completed_session(now):
            raise Refused("only the latest completed session is recorded; use no --as-of")
        with open_read_only(settings) as conn:
            if not save and day != last_completed_session(now):
                # a preview of a past date stops at the same edge as `explore run`; only the
                # forward night reads beyond it, and that one is recorded
                edge = read_limit(conn, settings.explore.fence_date)
                if day >= edge[0]:
                    raise Refused(
                        f"screen: {day} is at or past the {edge[1]} {edge[0]}; "
                        "only the latest completed session may be screened there"
                    )
            if save:
                have, before = screens.bar_coverage(conn, day, now)
                floor = PicksConfig().screen_min_coverage
                if have == 0 or (before and have < floor * before):
                    raise Refused(
                        f"screen: {have} securities have a bar on {day} against {before} the "
                        "session before; the night's prices have not landed, nothing recorded"
                    )
            found = screens.evaluate(conn, settings, spec, day, now)
        text = _show(spec, day, found)
        if save:
            new = screens.record_screen(path, spec, day, found, now)
            text += f"\nrecorded in {path}" if new else f"\nalready recorded in {path}"
        return text
    except (screens.ScreenError, record.RecordError, OSError, ValueError) as exc:
        raise Refused(f"screen: {exc}") from None


def control_list(settings: Settings, screen_id: str, day: date | None, out: Path | None) -> str:
    """The control book's pick file from the recorded list of `screen_id` (the latest, or
    `day`'s). Prints the file, or writes it to `out`."""
    path = screens.screens_path(settings.store.path)
    cfg = PicksConfig().select("control")
    try:
        rows = [r for r in record.read_chained(path) if r["screen_id"] == screen_id]
        if day is not None:
            rows = [r for r in rows if r["list_date"] == day.isoformat()]
        if not rows:
            raise Refused(f"no recorded list for screen {screen_id}{f' on {day}' if day else ''}")
        picks = screens.control_list(rows[-1], cfg, settings.risk)
    except (screens.ScreenError, record.RecordError) as exc:
        raise Refused(f"control-list: {exc}") from None
    text = screens.pick_file_text(picks)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        return f"{len(picks.picks)} names for {picks.list_date} -> {out}"
    return text
