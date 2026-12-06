"""Screens: a frozen explore question evaluated for ONE date, recorded the night it runs.

A screen file is an explore question file (`explore/spec.py`, conditions from
`explore/conditions.py`, the same universe filters, the same as-of readers) plus a
`[screen]` table naming the screen, how many names the control book takes and the
mechanical rank that orders them:

    [screen]
    id = "decline-63"
    top_n = 20
    [screen.rank]
    by = "dollar_volume"   # or "return" (with `n` sessions)
    order = "highest"      # or "lowest"

A screen reads **conditions only**: it never builds an outcome, so a recorded list cannot
depend on what happened after its date. It runs forward (decision on #3789): the list is
computed and appended to a hash-chained record on the night of its session, and that
record, never a recomputation, is what the pack column and the control book read. Records
live in `<store folder>/discovery/screens.jsonl`.

The date is read as of `known_by` (the pack's instant: the end of the day, never past now);
bars of later sessions are not in the panel, so data known after the date changes nothing.
Unlike `explore run`, a screen is not clipped at the holdout fence: it reads conditions on
today's data and never an outcome.

TODO(#3784 PR 2): take the screen from a findings-register id instead of a file path; the
record already carries the spec hash, which becomes the finding's spec hash.
"""

from __future__ import annotations

import csv
import fcntl
import hashlib
import io
import tomllib
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

import duckdb
import polars as pl

from tradepartner.calendar import all_sessions, is_session, last_completed_session
from tradepartner.config import RiskConfig, Settings
from tradepartner.explore.conditions import Ctx, unsynced_crossing_names
from tradepartner.explore.engine import eligibility, event_flags, load
from tradepartner.explore.spec import Question, QuestionError, parse_question
from tradepartner.picks import record
from tradepartner.picks.rules import Pick, PickList, PicksConfig, weight_cap
from tradepartner.store.asof import securities_first_traded_since

DIRNAME = "discovery"
FILENAME = "screens.jsonl"
RANKS = ("return", "dollar_volume")
ORDERS = ("highest", "lowest")
#: bars per name before the date the panel keeps beyond the longest condition window (the
#: 20-bar median dollar volume needs 20; the margin covers a day a bar is missing)
MARGIN_SESSIONS = 30
#: event conditions whose greedy spacing state depends on all earlier bars
GREEDY_CONDITIONS = frozenset({"first_crossing_return", "had_event"})
#: the control book's `model` field: its picks come from code, never a model
CONTROL_MODEL = "mechanical"


class ScreenError(ValueError):
    """A screen file or a request that cannot be honoured."""


@dataclass(frozen=True)
class Rank:
    """How candidates are ordered: `return` over `n` sessions or the 20-bar median dollar
    volume, `highest` or `lowest` first."""

    by: str
    order: str
    n: int | None = None


@dataclass(frozen=True)
class ScreenSpec:
    """A parsed screen file. `sha256` is the digest of the file's bytes."""

    screen_id: str
    top_n: int
    rank: Rank
    question: Question
    sha256: str
    #: sessions of each name's own bars read before the date, for a screen whose events
    #: keep greedy state (crossings with spacing). None for every other screen.
    lookback_sessions: int | None = None

    def params(self) -> dict[str, Any]:
        """The spec as plain JSON-able data, recorded beside every list."""
        return {
            "question": self.question.params(),
            "expected_sign": self.question.expected_sign,
            "top_n": self.top_n,
            "rank": {"by": self.rank.by, "order": self.rank.order, "n": self.rank.n},
            **(
                {"lookback_sessions": self.lookback_sessions}
                if self.lookback_sessions is not None
                else {}
            ),
        }


@dataclass(frozen=True)
class Candidate:
    """One name that met the screen on its date, with its place in the rank."""

    security_id: str
    ticker: str
    rank_value: float | None
    position: int


def parse_screen(raw: bytes) -> ScreenSpec:
    """Parse a screen file's bytes. Raises `ScreenError` naming the problem."""
    try:
        d = tomllib.loads(raw.decode("utf-8"))
        question = parse_question(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, QuestionError) as exc:
        raise ScreenError(str(exc)) from None
    tbl = d.get("screen")
    if not isinstance(tbl, dict):
        raise ScreenError("a screen file needs a [screen] table")
    extra = set(tbl) - {"id", "top_n", "rank", "lookback_sessions"}
    if extra:
        raise ScreenError(f"unknown [screen] keys: {sorted(extra)}")
    sid = tbl.get("id")
    if not isinstance(sid, str) or not sid or any(c in sid for c in " /\\\t\n"):
        raise ScreenError("screen.id must be a non-empty name without spaces or slashes")
    top_n = tbl.get("top_n")
    if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1:
        raise ScreenError("screen.top_n must be a positive whole number")
    r = tbl.get("rank")
    if not isinstance(r, dict) or set(r) - {"by", "order", "n"}:
        raise ScreenError("screen.rank must be a table with by, order (and n for `return`)")
    by, order, n = r.get("by"), r.get("order"), r.get("n")
    if by not in RANKS or order not in ORDERS:
        raise ScreenError(f"screen.rank.by must be one of {RANKS} and order one of {ORDERS}")
    if by == "return" and (isinstance(n, bool) or not isinstance(n, int) or n < 1):
        raise ScreenError("screen.rank.n must be a positive whole number for a `return` rank")
    if by == "dollar_volume" and n is not None:
        raise ScreenError("screen.rank.n applies only to a `return` rank")
    u = question.universe
    if u.start is not None or u.end is not None:
        raise ScreenError("a screen runs on one date: universe.start and universe.end are refused")
    lookback = tbl.get("lookback_sessions")
    greedy = any(c.name in GREEDY_CONDITIONS for c in question.event)
    if lookback is not None and (
        isinstance(lookback, bool) or not isinstance(lookback, int) or lookback < 1
    ):
        raise ScreenError("screen.lookback_sessions must be a positive whole number")
    if greedy and lookback is None:
        raise ScreenError("a screen with a greedy crossing needs screen.lookback_sessions")
    if lookback is not None and not greedy:
        raise ScreenError("screen.lookback_sessions applies only to a greedy crossing screen")
    for c in question.event:
        if c.name in GREEDY_CONDITIONS and (
            c.params["min_price"] != u.min_price
            or c.params["min_median_dollar_volume"] != u.min_median_dollar_volume
        ):
            raise ScreenError(f"{c.name} eligibility must match [universe]")
    return ScreenSpec(
        sid, top_n, Rank(by, order, n), question, hashlib.sha256(raw).hexdigest(), lookback
    )


def load_screen(path: Path) -> ScreenSpec:
    """Read and parse a screen file."""
    return parse_screen(path.read_bytes())


def screens_path(store_path: str | Path) -> Path:
    """The record's file: in the store's folder under `discovery/`, beside the store file."""
    return Path(store_path).parent / DIRNAME / FILENAME


def _lookback_start(
    conn: duckdb.DuckDBPyConnection,
    spec: ScreenSpec,
    day: date,
    t: datetime,
    lookback: int | None = None,
) -> date | None:
    """The first session the panel needs so every name's windows ending on `day` are complete.

    Conditions count each stock's own bars, not calendar sessions, so a name back from a
    halt needs its last `widest + MARGIN_SESSIONS` bars: the start is the earliest session
    of that many bars over every name with a bar on `day`. None (read all) when no name has
    that many bars."""
    lookback = lookback if lookback is not None else spec.lookback_sessions
    if lookback is not None:
        # A greedy crossing scan keeps state from earlier crossings, so its window is the
        # file's pinned number of calendar sessions (plus the margin) before `day`. It is
        # not the per-name bar count below: one sparsely traded name would push that start
        # back to the first bar in the store and read the whole history.
        sessions = [d for d in all_sessions() if d <= day]
        cut = len(sessions) - (lookback + MARGIN_SESSIONS)
        return sessions[cut] if cut > 0 else None
    widest = 1
    for c in (*spec.question.event, *spec.question.comparison):
        n = c.params.get("n")
        widest = max(widest, (n + 1) if isinstance(n, int) else 1)
    if spec.rank.n is not None:
        widest = max(widest, spec.rank.n + 1)
    row = conn.execute(
        "WITH r AS (SELECT security_id, session, volume FROM prices_daily WHERE session <= ? "
        "AND known_at <= ? QUALIFY row_number() OVER ("
        "PARTITION BY security_id, session ORDER BY known_at DESC) = 1), "
        "b AS (SELECT security_id, session, row_number() OVER ("
        "PARTITION BY security_id ORDER BY session DESC) AS rn FROM r WHERE volume > 0) "
        "SELECT min(session) FROM b WHERE rn = ? AND security_id IN "
        "(SELECT security_id FROM b WHERE rn = 1 AND session = ?)",
        [day, t, widest + MARGIN_SESSIONS, day],
    ).fetchone()
    return None if row is None or row[0] is None else row[0]


def _unsynced(ctx: Ctx, spec: ScreenSpec, only: set[str] | None) -> bool:
    """Whether any name's greedy crossing scan may depend on bars before the panel."""
    for c in spec.question.event:
        if c.name not in GREEDY_CONDITIONS:
            continue
        a = c.params
        if c.name == "had_event":
            unsynced = unsynced_crossing_names(ctx, {**a, "n": a["crossing_n"]}, int(a["n"]), only)
        else:
            unsynced = unsynced_crossing_names(ctx, a, 0, only)
        if unsynced:
            return True
    return False


def known_by(day: date, now: datetime) -> datetime:
    """The instant the day is read as of: its end in UTC, never past `now` (the pack's)."""
    return min(now, datetime.combine(day, time(23, 59, 59), tzinfo=UTC))


def evaluate(
    conn: duckdb.DuckDBPyConnection, settings: Settings, spec: ScreenSpec, day: date, now: datetime
) -> list[Candidate]:
    """Every name that meets the screen on `day`, in rank order (ties by security id).

    Reads the as-of panel only up to `day` and builds no outcome. A date that is not a
    session, or lies in the future, is refused."""
    if not is_session(day):
        raise ScreenError(f"{day} is not a trading session")
    if day > last_completed_session(now):
        raise ScreenError(f"{day} has not closed yet")
    lookback = spec.lookback_sessions
    while True:
        start = _lookback_start(conn, spec, day, known_by(day, now), lookback)
        q = replace(spec.question, universe=replace(spec.question.universe, start=start))
        ld = load(conn, settings, q, known_by(day, now), day)
        if start is None or lookback is None:
            break
        # a name whose first stored bar is inside the window has no unseen history
        seen_whole = securities_first_traded_since(conn, start, known_by(day, now))
        only = {str(x) for x in ld.p["security_id"].unique()} - seen_whole
        if ld.common_ids is not None:
            only &= set(ld.common_ids)
        if not _unsynced(ld.ctx, spec, only):
            break
        # a name's greedy crossing state may still depend on bars before the window:
        # read twice as far back, never trust a truncated scan
        lookback *= 2
        del ld  # one panel in memory at a time
    ev, _ = event_flags(ld, q)
    rank = spec.rank
    value = (
        pl.col("close") / pl.col("close").shift(rank.n).over("security_id") - 1
        if rank.by == "return" and rank.n is not None
        else pl.col("dv20")
    )
    hit = (
        ld.p.with_columns(ev.alias("ev"), value.alias("rank_value"))
        .filter((pl.col("session") == day) & pl.col("ev") & eligibility(q, ld.bench, ld.common_ids))
        .select("security_id", "rank_value")
    )
    if hit.is_empty():
        return []
    ordered = hit.sort(
        ["rank_value", "security_id"],
        descending=[rank.order == "highest", False],
        nulls_last=True,
    )
    tickers = _tickers(conn, ordered["security_id"].to_list(), day, known_by(day, now))
    return [
        Candidate(sid, tickers[sid], v, i)
        for i, (sid, v) in enumerate(ordered.iter_rows(), start=1)
        if sid in tickers
    ]


def bar_coverage(conn: duckdb.DuckDBPyConnection, day: date, now: datetime) -> tuple[int, int]:
    """(securities with a bar on `day`, with a bar on the session before), both as known at
    the read instant. A night whose bars have not landed shows a short first number."""
    prev = [s for s in all_sessions() if s < day][-1]
    t = known_by(day, now)
    counts = []
    for d in (day, prev):
        row = conn.execute(
            "SELECT count(DISTINCT security_id) FROM prices_daily WHERE session = ? "
            "AND known_at <= ?",
            [d, t],
        ).fetchone()
        counts.append(int(row[0]) if row else 0)
    return counts[0], counts[1]


def _tickers(
    conn: duckdb.DuckDBPyConnection, ids: list[str], day: date, t: datetime
) -> dict[str, str]:
    """The ticker each security carried on `day`, as the store knew it at `t`."""
    rows = conn.execute(
        "SELECT security_id, ticker FROM listings WHERE security_id = ANY(?) AND valid_from <= ? "
        "AND known_at <= ? AND NOT retracted QUALIFY row_number() OVER ("
        "PARTITION BY security_id ORDER BY valid_from DESC, known_at DESC) = 1",
        [ids, day, t],
    ).fetchall()
    return {sid: tick for sid, tick in rows}


def record_screen(
    path: Path, spec: ScreenSpec, day: date, candidates: list[Candidate], recorded_at: datetime
) -> bool:
    """Append the list for `day`. True when newly stored, False when the same list is already
    there. Only the latest completed session may be recorded, so every row is written the
    night it is true and none is a later recomputation. A different list or spec for a
    stored (screen, date) is refused: that disagreement is the signal to investigate (#3789)."""
    if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
        raise record.RecordError("recorded_at must be tz-aware")
    if day != last_completed_session(recorded_at):
        raise record.RecordError(
            f"{day} is not the latest completed session; a screen is recorded the night it runs"
        )
    body: dict[str, object] = {
        "screen_id": spec.screen_id,
        "spec_sha256": spec.sha256,
        "spec": spec.params(),
        "list_date": day.isoformat(),
        "recorded_at": recorded_at.astimezone(UTC).isoformat(),
        "candidates": [[c.ticker, c.security_id, c.rank_value, c.position] for c in candidates],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    # one lock over the duplicate check and the append: two overlapping runs cannot both
    # read the same last hash (every screen shares this chain)
    with path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            for old in record.read_chained(path):
                if old["screen_id"] == spec.screen_id and old["list_date"] == body["list_date"]:
                    same = (
                        old["spec_sha256"] == spec.sha256
                        and old["candidates"] == body["candidates"]
                    )
                    if same:
                        return False
                    raise record.RecordError(
                        f"a different list for screen {spec.screen_id} on {day} is stored; "
                        "records are not edited"
                    )
            record.append_chained(path, body)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    return True


def recorded(path: Path, day: date, screen_id: str | None = None) -> list[dict[str, object]]:
    """The stored rows for `day` (of one screen when `screen_id` is given), chain checked."""
    return [
        r
        for r in record.read_chained(path)
        if r["list_date"] == day.isoformat() and screen_id in (None, r["screen_id"])
    ]


def is_avoid(row: dict[str, object]) -> bool:
    """Whether a recorded screen is an avoid list (old unsigned records remain neutral)."""
    spec = row.get("spec")
    return isinstance(spec, dict) and spec.get("expected_sign") == -1


def candidates_by_security(rows: list[dict[str, object]]) -> dict[str, list[str]]:
    """Security id -> signed screen labels for the analyst pack column."""
    out: dict[str, list[str]] = {}
    for r in rows:
        label = f"AVOID {r['screen_id']}" if is_avoid(r) else str(r["screen_id"])
        for _tick, sid, _value, _pos in r["candidates"]:  # type: ignore[attr-defined]
            out.setdefault(str(sid), []).append(label)
    return out


def round_weight(weight: float) -> float:
    """`weight` cut DOWN to the six decimals a pick file carries, so a written weight never
    passes the cap the unrounded one met (the writer and the verifier both use this)."""
    return float(Decimal(repr(weight)).quantize(Decimal("0.000001"), rounding=ROUND_DOWN))


def control_list(row: dict[str, object], cfg: PicksConfig, risk: RiskConfig) -> PickList:
    """The control book's list from one recorded screen row: the top `top_n` candidates in
    the recorded rank order, equal weight (never over the book's cap). Mechanical: no model.
    Raises `ScreenError` when the book cannot hold `top_n` names."""
    if is_avoid(row):
        raise ScreenError(f"screen {row['screen_id']} is an avoid list, not a long control list")
    top_n = int(row["spec"]["top_n"])  # type: ignore[index]
    if top_n > cfg.profile.max_names:
        raise ScreenError(f"top_n {top_n} exceeds the book's max_names {cfg.profile.max_names}")
    weight = round_weight(min(1.0 / top_n, weight_cap(cfg, risk)))
    by = row["spec"]["rank"]  # type: ignore[index]
    picks = []
    for tick, _sid, value, pos in row["candidates"][:top_n]:  # type: ignore[index]
        shown = "n/a" if value is None else f"{value:.4g}"
        reason = (
            f"screen {row['screen_id']} rank {pos} by {by['by']} {by['order']} ({shown}); "
            f"spec {str(row['spec_sha256'])[:12]}"
        )
        picks.append(Pick(str(tick), weight, reason))
    return PickList(
        date.fromisoformat(str(row["list_date"])),
        tuple(picks),
        CONTROL_MODEL,
        f"screen:{row['screen_id']}:{str(row['spec_sha256'])[:12]}",
    )


def verify_control_list(
    picks: PickList, store_path: str | Path, cfg: PicksConfig, risk: RiskConfig
) -> None:
    """Raise `ScreenError` unless `picks` is exactly the list `control_list` builds from a
    recorded screen row: the control book takes nothing a person or model wrote."""
    parts = picks.prompt_version.split(":")
    if picks.model != CONTROL_MODEL or len(parts) != 3 or parts[0] != "screen":
        raise ScreenError("the control book takes only a list from `discovery control-list`")
    for row in recorded(screens_path(store_path), picks.list_date, parts[1]):
        if not str(row["spec_sha256"]).startswith(parts[2]):
            continue
        want = control_list(row, cfg, risk)
        got = [(p.ticker, round_weight(p.weight)) for p in picks.picks]
        if got == [(p.ticker, round_weight(p.weight)) for p in want.picks]:
            return
        raise ScreenError(f"the list differs from the recorded screen list of {picks.list_date}")
    raise ScreenError(f"no recorded list of screen {parts[1]} on {picks.list_date}")


def pick_file_text(picks: PickList) -> str:
    """`picks run --file` text for `picks` (the format `parse_pick_file` reads)."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["ticker", "weight", "reason"])
    for p in picks.picks:
        w.writerow([p.ticker, f"{round_weight(p.weight):.6f}", p.reason])
    return (
        f"list_date: {picks.list_date}\nmodel: {picks.model}\n"
        f"prompt_version: {picks.prompt_version}\n{buf.getvalue()}"
    )
