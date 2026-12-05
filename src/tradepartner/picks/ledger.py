"""The prediction ledger: one dated, falsifiable claim per row, scored when its horizon ends.

Spike (owner direction 2026-12-02): the unit of evidence is the individual prediction, not
the portfolio. A screen lists candidates, an analyst picks some, a skeptic cuts some, a few
are traded; every one is scored, traded or not, so the analyst's value over the screen can be
measured. Pure rules, rows and statistics here; the store edge is `ledger_cmd.py`.

Files, per book, beside the list records (`data/picks/<book>/`): `predictions.jsonl` and
`resolutions.jsonl`. Each is hash-chained and append-only: a row is never edited, a
correction is a new row that names the old id (`corrects`). Free text (`reason`,
`sell_condition`) is untrusted: it is stored as given and printed only through `inert`.

Claim (the only one in this version): the name beats its comparison over `horizon` sessions.
Entry is the open of the session after `asof`, exit the close of the `horizon`-th session
counting the entry session as the first. Short claims flip the sign of the excess.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from itertools import pairwise
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from tradepartner.calendar import is_session, next_session, session_open
from tradepartner.picks.record import RecordError, _append, _digest, _rows

PREDICTIONS = "predictions.jsonl"
RESOLUTIONS = "resolutions.jsonl"
CANDIDATES = "candidates.jsonl"
SOURCES = (
    "screen",
    "analyst",
    "analyst_pass",
    "skeptic_cut",
    "mechanical",
    "human",
    "random_control",
)
#: sources whose rows must state a probability (the Brier comparison needs it)
PROBABILITY_SOURCES = ("analyst", "analyst_pass", "human")
COMPARISONS = ("sector", "SPY", "same_screen")
DIRECTIONS = ("long", "short")
CLAIM = "beats_comparison"
_CHAIN_KEYS = ("prev", "hash")


class LedgerConfig(BaseSettings):
    """Ledger knobs, from `LEDGER_*` env vars."""

    model_config = SettingsConfigDict(env_prefix="LEDGER_", extra="ignore")

    max_horizon_sessions: int = Field(default=60, gt=0)
    #: random same-sector names recorded beside each analyst prediction, and their seed
    control_n: int = Field(default=5, ge=0)
    control_seed: int = 0
    #: most peers a sector comparison averages (a seeded sample of the sorted peers)
    sector_peers_max: int = Field(default=30, gt=0)
    #: report: resolved analyst predictions listed, and characters of free text shown
    sample_rows: int = Field(default=3, ge=0)
    reason_chars: int = Field(default=80, gt=0)
    probability_bucket_edges: tuple[float, ...] = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0)


@dataclass(frozen=True)
class Prediction:
    """One ledger row's body (the chain fields are added on write)."""

    run_id: str
    book: str
    asof: date
    known_at: datetime
    security_id: str
    ticker: str
    source: str
    screen: str
    screen_version: str
    direction: str
    horizon: int
    comparison: str
    probability: float | None
    reason: str
    sell_condition: str
    model: str
    prompt_version: str
    traded: bool = False
    order_ids: tuple[str, ...] = ()
    corrects: str = ""
    control_for: str = ""
    claim: str = CLAIM
    data_use: str = "own"
    archive_sha256: str = ""

    @property
    def id(self) -> str:
        """Deterministic: the same claim by the same source on the same day has one id."""
        key = "|".join(
            (
                self.book,
                self.asof.isoformat(),
                self.ticker,
                self.source,
                self.claim,
                str(self.horizon),
                self.comparison,
                self.corrects,
                self.control_for,
            )
        )
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    def body(self) -> dict[str, object]:
        """The row as stored (UTC `known_at`, ISO dates)."""
        return {
            "id": self.id,
            "run_id": self.run_id,
            "book": self.book,
            "asof": self.asof.isoformat(),
            "known_at": self.known_at.isoformat(),
            "security_id": self.security_id,
            "ticker": self.ticker,
            "source": self.source,
            "screen": self.screen,
            "screen_version": self.screen_version,
            "direction": self.direction,
            "claim": self.claim,
            "horizon": self.horizon,
            "comparison": self.comparison,
            "probability": self.probability,
            "reason": self.reason,
            "sell_condition": self.sell_condition,
            "model": self.model,
            "prompt_version": self.prompt_version,
            "traded": self.traded,
            "order_ids": list(self.order_ids),
            "corrects": self.corrects,
            "control_for": self.control_for,
            "data_use": self.data_use,
            "archive_sha256": self.archive_sha256,
        }


def from_body(row: Mapping[str, object]) -> Prediction:
    """Rebuild a prediction from a stored row."""
    prob = row["probability"]
    return Prediction(
        run_id=str(row["run_id"]),
        book=str(row["book"]),
        asof=date.fromisoformat(str(row["asof"])),
        known_at=datetime.fromisoformat(str(row["known_at"])),
        security_id=str(row["security_id"]),
        ticker=str(row["ticker"]),
        source=str(row["source"]),
        screen=str(row["screen"]),
        screen_version=str(row["screen_version"]),
        direction=str(row["direction"]),
        horizon=int(str(row["horizon"])),
        comparison=str(row["comparison"]),
        probability=None if prob is None else float(str(prob)),
        reason=str(row["reason"]),
        sell_condition=str(row["sell_condition"]),
        model=str(row["model"]),
        prompt_version=str(row["prompt_version"]),
        traded=bool(row["traded"]),
        order_ids=tuple(str(x) for x in row["order_ids"]),  # type: ignore[attr-defined]
        corrects=str(row["corrects"]),
        control_for=str(row["control_for"]),
        claim=str(row["claim"]),
        data_use=str(row.get("data_use", "own")),
        archive_sha256=str(row.get("archive_sha256", "")),
    )


def read_chain(path: Path) -> list[dict[str, object]]:
    """Every row of a chained file in order, bodies only, after checking the chain."""
    prev, out = "", []
    try:
        rows = _rows(path)
    except ValueError:
        raise RecordError(
            f"{path.name} has a line that is not valid JSON (a half-written append?). It is not "
            "repaired automatically: inspect the last line and restore or truncate it by hand"
        ) from None
    for row in rows:
        body = {k: v for k, v in row.items() if k not in _CHAIN_KEYS}
        if row.get("prev") != prev or row.get("hash") != _digest(prev, body):
            raise RecordError(f"{path.name} does not verify (edited or reordered)")
        prev = str(row["hash"])
        out.append(body)
    return out


def append_chain(path: Path, bodies: Sequence[dict[str, object]]) -> None:
    """Append `bodies` to a chained file; the file is verified first, rows are never edited."""
    rows = read_chain(path)
    prev = _digest_of_last(path) if rows else ""
    for body in bodies:
        h = _digest(prev, body)
        _append(path, {**body, "prev": prev, "hash": h})
        prev = h


def _digest_of_last(path: Path) -> str:
    return str(_rows(path)[-1]["hash"])


def predictions(directory: Path) -> list[Prediction]:
    """Every stored prediction in order (chain verified)."""
    return [from_body(r) for r in read_chain(directory / PREDICTIONS)]


def candidates(directory: Path) -> list[dict[str, object]]:
    """Reviewed names without a quantified prediction."""
    return read_chain(directory / CANDIDATES)


def valid_data_use(tag: str) -> bool:
    """Accepted provenance tags: own data or a named research-only vendor."""
    return tag == "own" or bool(re.fullmatch(r"research_only:[A-Za-z0-9_.-]+", tag))


def resolutions(directory: Path) -> list[dict[str, object]]:
    """Every stored resolution row in order (chain verified)."""
    return read_chain(directory / RESOLUTIONS)


def latest_resolution(rows: Sequence[Mapping[str, object]]) -> dict[str, Mapping[str, object]]:
    """Prediction id -> its last resolution row."""
    return {str(r["prediction_id"]): r for r in rows}


def check(
    p: Prediction,
    cfg: LedgerConfig,
    *,
    have: set[str],
    now: datetime,
    known_ids: Mapping[str, Prediction],
    require_probability: bool = True,
) -> list[str]:
    """Refusals for one prediction, as lines. `have` holds the stored ids plus those of the
    batch so far; `known_ids` the stored ids a correction may name."""
    bad: list[str] = []
    who = f"{p.ticker} ({inert(p.source, 20)})"
    if p.source not in SOURCES:
        bad.append(f"{who}: source must be one of {', '.join(SOURCES)}")
    if not valid_data_use(p.data_use):
        bad.append(f"{who}: data_use must be own or research_only:<vendor>")
    if p.archive_sha256 and not re.fullmatch(r"[0-9a-f]{64}", p.archive_sha256):
        bad.append(f"{who}: archive_sha256 must be a SHA-256 hex digest")
    if p.direction not in DIRECTIONS:
        bad.append(f"{who}: direction must be long or short")
    if p.claim != CLAIM:
        bad.append(f"{who}: only the claim {CLAIM!r} is supported")
    if not 1 <= p.horizon <= cfg.max_horizon_sessions:
        bad.append(f"{who}: horizon must be 1 to {cfg.max_horizon_sessions} sessions")
    if p.comparison not in COMPARISONS:
        bad.append(f"{who}: comparison must be one of {', '.join(COMPARISONS)}")
    if p.comparison == "same_screen" and not p.screen:
        bad.append(f"{who}: comparison same_screen needs a `screen:` line")
    if require_probability and p.source in PROBABILITY_SOURCES and p.probability is None:
        bad.append(f"{who}: a stated probability is required for source {p.source}")
    if p.probability is not None and not (
        math.isfinite(p.probability) and 0.0 <= p.probability <= 1.0
    ):
        bad.append(f"{who}: probability must be between 0 and 1")
    if now.tzinfo is None or now.utcoffset() is None:
        bad.append(f"{who}: known_at must be tz-aware")
    elif not is_session(p.asof):
        bad.append(f"{who}: {p.asof} is not a trading session")
    elif now >= session_open(next_session(p.asof)):
        bad.append(f"{who}: known_at {now.isoformat()} is not before the next session open")
    old = known_ids.get(p.corrects) if p.corrects else None
    if p.corrects and old is None:
        bad.append(f"{who}: corrects {p.corrects}, which is not a stored prediction")
    elif old is not None and (old.asof, old.ticker, old.book) != (p.asof, p.ticker, p.book):
        bad.append(f"{who}: a correction must keep the old row's date, ticker and book")
    if p.id in have:
        bad.append(f"{who}: already recorded for {p.asof} (id {p.id})")
    return bad


def exit_session(asof: date, horizon: int) -> tuple[date, date]:
    """(entry session, exit session): entry is the first session after `asof`, exit the
    `horizon`-th session counting the entry session as the first."""
    entry = next_session(asof)
    day = entry
    for _ in range(horizon - 1):
        day = next_session(day)
    return entry, day


def draw_control(
    prediction_id: str, pool: Sequence[str], n: int, seed: int, exclude: set[str]
) -> list[str]:
    """`n` names from `pool` (sorted, minus `exclude`), reproducible from `seed`."""
    names = sorted(set(pool) - exclude)
    rng = random.Random(f"{seed}|{prediction_id}")
    return sorted(rng.sample(names, min(n, len(names))))


def inert(text: str, limit: int) -> str:
    """Untrusted text made safe to print: control characters (including escapes and line
    breaks) become spaces, markup brackets are dropped, it is cut at `limit` characters and
    printed as a JSON string so it reads as data."""
    flat = re.sub("[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", text)
    flat = re.sub(r"[<>`]", "", flat).strip()
    return json.dumps(flat[:limit], ensure_ascii=True)


# ---- statistics (pure) -------------------------------------------------------------------


@dataclass(frozen=True)
class Stat:
    """Numbers for one group of resolved predictions."""

    n: int
    hit_rate: float | None
    mean_excess: float | None
    se: float | None
    clusters: int
    brier: float | None
    brier_n: int


def clustered_se(
    values: Sequence[float],
    clusters: Sequence[object],
    span: Mapping[object, tuple[int, int]] | None = None,
    reach: int = 0,
) -> float | None:
    """Standard error of the mean with clusters (entry dates): sqrt(G/(G-1) * sum over
    clusters of (sum of deviations)^2) / n. None with fewer than two clusters.

    Fixed blocks split windows that straddle a block edge. With `span` (a cluster's first and
    last entry ordinal) and `reach` (the horizon-wide block, in days), neighbouring clusters
    (in first-date order) where the later starts less than `reach` days after the earlier
    ends get a full-weight lag-1 cross term (Hansen-Hodrick, as their windows share bars);
    it only ever raises the variance."""
    n = len(values)
    groups: dict[object, float] = defaultdict(float)
    if n == 0:
        return None
    mean = sum(values) / n
    for v, c in zip(values, clusters, strict=True):
        groups[c] += v - mean
    g = len(groups)
    if g < 2:
        return None
    var = sum(s * s for s in groups.values())
    if span is not None and reach > 0:
        order = sorted(groups, key=lambda k: span[k][0])
        cross = sum(
            groups[a] * groups[b] for a, b in pairwise(order) if span[b][0] - span[a][1] < reach
        )
        var += max(2 * cross, 0.0)  # never lowers the plain variance
    return math.sqrt(g / (g - 1) * var) / n


@dataclass(frozen=True)
class Scored:
    """A resolved prediction: the row and its direction-adjusted excess return."""

    pred: Prediction
    excess: float

    @property
    def hit(self) -> bool:
        """The claim came true: it beat its comparison."""
        return self.excess > 0


def cluster_labels(preds: Sequence[Prediction]) -> list[int]:
    """Dependence clusters for the standard error. Entry dates fall into blocks one horizon
    wide (rows whose windows overlap share bars); rows in one block are one cluster, and so
    are rows of the same name (any source, any horizon) whose entry dates are less than a
    block apart. Clusters are the connected pieces of those two links."""
    block = max((p.horizon for p in preds), default=1) * 7 // 5 + 1
    parent = list(range(len(preds)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        parent[find(i)] = find(j)

    first_in_block: dict[int, int] = {}
    last_of_name: dict[str, int] = {}
    for i in sorted(range(len(preds)), key=lambda k: preds[k].asof):
        key = preds[i].asof.toordinal() // block
        union(i, first_in_block.setdefault(key, i))
        prev = last_of_name.get(preds[i].ticker)
        if prev is not None and (preds[i].asof - preds[prev].asof).days < block:
            union(i, prev)
        last_of_name[preds[i].ticker] = i
    return [find(i) for i in range(len(preds))]


def stat(rows: Sequence[Scored]) -> Stat:
    """Count, hit rate, mean excess, clustered SE and Brier score of `rows`."""
    n = len(rows)
    xs = [r.excess for r in rows]
    blocks = cluster_labels([r.pred for r in rows])
    probs = [(r.pred.probability, r.hit) for r in rows if r.pred.probability is not None]
    brier = sum((p - float(h)) ** 2 for p, h in probs) / len(probs) if probs else None
    reach = max((r.pred.horizon for r in rows), default=1) * 7 // 5 + 1
    first: dict[object, tuple[int, int]] = {}
    for r, b in zip(rows, blocks, strict=True):
        o = r.pred.asof.toordinal()
        lo, hi = first.get(b, (o, o))
        first[b] = (min(lo, o), max(hi, o))
    return Stat(
        n,
        sum(r.hit for r in rows) / n if n else None,
        sum(xs) / n if n else None,
        clustered_se(xs, blocks, first, reach),
        len(set(blocks)),
        brier,
        len(probs),
    )


def paired_difference(
    a: Sequence[Scored], b: Sequence[Scored]
) -> tuple[float | None, float | None, int, int, int]:
    """Mean excess of `a` minus `b` over the same (screen, entry date, run, horizon,
    comparison) cells, so excess over different spans or from different attempts is never
    subtracted: a date's value is the mean over its cells of (mean a - mean b); the SE
    clusters those date values in blocks one horizon wide (as `cluster_labels` does).
    Returns (difference, se, dates, a rows used, b rows used)."""
    Cell = tuple[str, date, str, int, str]
    cells_a: dict[Cell, list[float]] = defaultdict(list)
    cells_b: dict[Cell, list[float]] = defaultdict(list)

    def cell(p: Prediction) -> Cell:
        return (p.screen, p.asof, p.run_id, p.horizon, p.comparison)

    for r in a:
        cells_a[cell(r.pred)].append(r.excess)
    for r in b:
        cells_b[cell(r.pred)].append(r.excess)
    both = sorted(set(cells_a) & set(cells_b))
    by_date: dict[date, list[float]] = defaultdict(list)
    for key in both:
        by_date[key[1]].append(
            sum(cells_a[key]) / len(cells_a[key]) - sum(cells_b[key]) / len(cells_b[key])
        )
    dates = sorted(by_date)
    days = [sum(by_date[d]) / len(by_date[d]) for d in dates]
    if not days:
        return None, None, 0, 0, 0
    diff = sum(days) / len(days)
    # dates closer than the longest horizon share bars: one cluster per horizon-wide block
    block = max((r.pred.horizon for r in [*a, *b]), default=1) * 7 // 5 + 1
    labels = [d.toordinal() // block for d in dates]
    first: dict[object, tuple[int, int]] = {}
    for d, lab in zip(dates, labels, strict=True):
        o = d.toordinal()
        lo, hi = first.get(lab, (o, o))
        first[lab] = (min(lo, o), max(hi, o))
    se = clustered_se(days, labels, first, block)
    return (
        diff,
        se,
        len(days),
        sum(len(cells_a[k]) for k in both),
        sum(len(cells_b[k]) for k in both),
    )


def control_percentile(
    analyst: Sequence[Scored],
    controls: Sequence[Scored],
    successor: Mapping[str, str] | None = None,
) -> tuple[float | None, int]:
    """Mean over analyst predictions that have resolved controls of the share of those
    controls with a lower excess, and how many predictions that covers. A corrected parent
    keeps only the controls built for its current terms (horizon, comparison, direction)."""
    by_parent: dict[str, list[Scored]] = defaultdict(list)
    for c in controls:
        parent = c.pred.control_for
        while successor and parent in successor:  # a corrected parent keeps its controls
            parent = successor[parent]
        by_parent[parent].append(c)
    shares = []
    for r in analyst:
        own = [
            c.excess
            for c in by_parent.get(r.pred.id, [])
            if (c.pred.horizon, c.pred.comparison, c.pred.direction)
            == (r.pred.horizon, r.pred.comparison, r.pred.direction)
        ]
        if own:
            shares.append(sum(1 for x in own if x < r.excess) / len(own))
    return (sum(shares) / len(shares) if shares else None), len(shares)


def _f(x: float | None, spec: str) -> str:
    return "n/a" if x is None else format(x, spec)


def stat_line(label: str, s: Stat) -> str:
    """One table row of numbers."""
    return (
        f"{label:<24} n={s.n:<5} dates={s.clusters:<4} hit={_f(s.hit_rate, '.3f'):<6} "
        f"mean_excess={_f(s.mean_excess, '+.4f'):<9} se={_f(s.se, '.4f'):<7} "
        f"brier={_f(s.brier, '.4f')} (n={s.brier_n}, baseline 0.2500)"
    )
