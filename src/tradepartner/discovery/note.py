"""The weekly note (design: issue #3784, component I): plain English, numbers by code, no LLM.

This module is pure: the figures in, the markdown text out. The read-only edge that gathers
the figures from the ledger, the findings register, attribution, nightly status and the
picks scoreboard is `note_cmd.py`.

Rules the text keeps (plan amendment C and D):
- every grouped number prints `n` and `n_independent` (rows that do not share entry blocks
  or names) with a cluster-robust interval;
- 30 rows is a display floor, not evidence: under it the number is held back, over it the
  number still needs its interval to exclude zero before it means anything;
- the analyst's lead over the unpicked screen says "can't tell yet" unless it is at least
  `tell_se` standard errors from zero;
- the skeptic's agreement with the analyst is agreement, never accuracy.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from statistics import NormalDist

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from tradepartner.picks.ledger import Prediction, cluster_labels, inert


class NoteConfig(BaseSettings):
    """Weekly note knobs, from `NOTE_*` env vars."""

    model_config = SettingsConfigDict(env_prefix="NOTE_", extra="ignore")

    #: a grouped number prints at this many rows or more (a printing floor, not evidence)
    min_group_n: int = Field(default=30, gt=0)
    #: "can't tell yet" unless the gap is at least this many standard errors from zero
    tell_se: float = Field(default=2.0, gt=0)
    #: coverage of the printed interval
    interval_level: float = Field(default=0.95, gt=0, lt=1)
    #: the days the "this week" counts look back
    look_back_days: int = Field(default=7, ge=1)
    #: the |t| bar a look passes at, for the chance-passes line
    bar_t: float = Field(default=2.0, gt=0)
    #: most finding lines printed (the rest are counted)
    max_lines: int = Field(default=10, ge=1)
    #: characters of a finding's statement shown
    statement_chars: int = Field(default=160, gt=0)

    @property
    def z(self) -> float:
        """The normal quantile of the interval."""
        return NormalDist().inv_cdf((1 + self.interval_level) / 2)


@dataclass(frozen=True)
class Figure:
    """A mean over `n` rows made of `n_independent` independent clusters, with its
    cluster-robust standard error (None below two clusters)."""

    n: int
    n_independent: int
    mean: float
    se: float | None


def clusters(preds: Sequence[Prediction]) -> int:
    """Independent clusters among `preds` (the ledger's dependence rule)."""
    return len(set(cluster_labels(preds)))


def show(f: Figure, cfg: NoteConfig, spec: str = "+.4f") -> str:
    """A figure as text: the mean, its interval, and always n and n_independent. Under the
    display floor the mean is held back (the counts are still shown)."""
    counts = f"n={f.n}, n_independent={f.n_independent}"
    if f.n < cfg.min_group_n:
        return f"held back ({counts}; under the display floor of {cfg.min_group_n})"
    if f.se is None:
        return f"{f.mean:{spec}} (no interval, fewer than two independent clusters; {counts})"
    half = cfg.z * f.se
    return (
        f"{f.mean:{spec}} ({cfg.interval_level:.0%} interval {f.mean - half:{spec}} to "
        f"{f.mean + half:{spec}}; {counts})"
    )


@dataclass(frozen=True)
class Paired:
    """The ledger's paired difference: analyst picks minus the unpicked screen candidates
    over the same (screen, date) cells. `n_independent` is the number of entry dates."""

    diff: float | None
    se: float | None
    n_independent: int
    n_analyst: int
    n_unpicked: int


def lead_line(p: Paired, cfg: NoteConfig) -> str:
    """The analyst-minus-unpicked sentence, with the "can't tell yet" rule."""
    head = "Analyst picks minus the unpicked screen candidates (same screen and date)"
    n = p.n_analyst + p.n_unpicked
    counts = (
        f"n={n} rows (analyst {p.n_analyst}, unpicked {p.n_unpicked}), "
        f"n_independent={p.n_independent} dates"
    )
    if p.diff is None:
        return f"{head}: no matching pairs yet. Can't tell yet."
    if min(p.n_analyst, p.n_unpicked) < cfg.min_group_n:
        return (
            f"{head}: held back ({counts}; under the display floor of {cfg.min_group_n}). "
            "Can't tell yet."
        )
    if p.se is None or p.se <= 0:
        return (
            f"{head}: {p.diff:+.4f}, no interval (fewer than two independent clusters; "
            f"{counts}). Can't tell yet."
        )
    half = cfg.z * p.se
    interval = f"{cfg.interval_level:.0%} interval {p.diff - half:+.4f} to {p.diff + half:+.4f}"
    base = f"{head}: {p.diff:+.4f} ({interval}; {counts})."
    if abs(p.diff) < cfg.tell_se * p.se:
        return f"{base} Can't tell yet: the gap is under {cfg.tell_se:g} standard errors."
    word = "ahead of" if p.diff > 0 else "behind"
    return (
        f"{base} The analyst is {word} the unpicked candidates by more than "
        f"{cfg.tell_se:g} standard errors."
    )


@dataclass(frozen=True)
class Agreement:
    """Names the analyst drafted and how many the skeptic kept, across `dates` entry dates."""

    kept: int
    cut: int
    dates: int


def agreement_line(a: Agreement, cfg: NoteConfig) -> str:
    """Agreement between the analyst and the skeptic, said as agreement."""
    total = a.kept + a.cut
    counts = f"n={total} drafted names, n_independent={a.dates} dates"
    if total == 0:
        return "Analyst and skeptic agreement: no drafted names recorded yet."
    if total < cfg.min_group_n:
        return (
            f"Analyst and skeptic agreement: held back ({counts}; under the display floor of "
            f"{cfg.min_group_n})."
        )
    return (
        f"Analyst and skeptic agreement: the skeptic kept {a.kept} of {total} drafted names "
        f"({a.kept / total:.0%}; {counts}). That is how often two agents agree, not how often "
        "either is right."
    )


@dataclass(frozen=True)
class BookLine:
    """One book against SPY: the scoreboard sentence, its detail and the switch state."""

    book: str
    sentence: str
    detail: str
    switch: str


@dataclass(frozen=True)
class LedgerView:
    """One book's prediction ledger as known at the run time."""

    book: str
    live: int
    made: int
    resolved_total: int
    resolved_week: int
    unresolvable: int
    by_source: tuple[tuple[str, Figure], ...]
    paired: Paired | None
    agreement: Agreement


@dataclass(frozen=True)
class AttributionView:
    """One book's attribution of resolved predictions: the all-rows parts and questions."""

    book: str
    attributed: int
    unresolved: int
    unattributable: int
    parts: tuple[tuple[str, Figure], ...]
    hotspots: tuple[str, ...]


@dataclass(frozen=True)
class FindingLine:
    """One finding in the register, with its derived status."""

    id: str
    status: str
    kind: str
    target: str
    statement: str
    n_events: int | None
    n_independent: int | None
    known_at: datetime
    looks_total: int


@dataclass(frozen=True)
class NoteData:
    """Everything the note says, gathered by the edge (all as known at `now`)."""

    now: datetime
    session: date
    books: tuple[BookLine, ...] = ()
    ledgers: tuple[LedgerView, ...] = ()
    attributions: tuple[AttributionView, ...] = ()
    findings: tuple[FindingLine, ...] = ()
    data_gaps: tuple[str, ...] = ()
    #: problems that need the owner (a broken chain, a failed nightly); the first leads
    needs: tuple[str, ...] = ()
    #: what the reads could not do (a missing file), for the open-questions list
    unread: tuple[str, ...] = ()
    status_text: str = ""
    status_ok: bool = True
    extra_questions: tuple[str, ...] = field(default=())


def chance_passes(looks: int, bar_t: float) -> float:
    """Passes expected by chance among `looks` null looks at a two-sided |t| bar."""
    return looks * math.erfc(bar_t / math.sqrt(2))


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def first_line(d: NoteData, cfg: NoteConfig) -> str:
    """One sentence on what changed this week."""
    since = d.now.timestamp() - cfg.look_back_days * 86400
    new = [f for f in d.findings if f.known_at.timestamp() > since]
    passed = sum(1 for f in new if f.kind != "null")
    made = sum(v.made for v in d.ledgers)
    resolved = sum(v.resolved_week for v in d.ledgers)
    health = "the nightly job is healthy" if d.status_ok else "the nightly job needs attention"
    return (
        f"What changed this week: {_plural(made, 'new prediction')} made, {resolved} resolved, "
        f"{_plural(len(new), 'new finding')} ({passed} passed the code's rule), and {health}."
    )


def _needs(d: NoteData) -> list[str]:
    items = list(d.needs)
    if not d.status_ok:
        items.append("discovery status reports ATTENTION (see the machine section)")
    return items


def render(d: NoteData, cfg: NoteConfig) -> str:
    """The note as markdown, from the figures alone."""
    out = [first_line(d, cfg)]
    needs = _needs(d)
    out.append(f"Needs you: {needs[0]}." if needs else "Nothing needs you.")
    out.append(
        f"Week ending {d.session}; everything below is as known at {d.now:%Y-%m-%d %H:%M} UTC."
    )
    out += [
        "",
        "How to read the numbers: excess is how much a pick beat what it was compared with "
        "(positive is good). n counts rows; n_independent counts rows that do not share days "
        "or names, which is the honest sample size. An interval that includes zero means no "
        f"real difference can be seen. {cfg.min_group_n} rows is a display floor, not "
        "evidence: it only decides when a number is printed, and a number above it still has "
        "to clear its interval to mean anything.",
        "",
        "## Books against SPY",
    ]
    if d.books:
        for b in d.books:
            out += [f"- {b.sentence}", f"  - {b.detail}", f"  - Switch: {b.switch}"]
    else:
        out.append("- No book scoreboard could be read.")

    out += ["", "## Predictions"]
    if not d.ledgers:
        out.append("- No prediction ledger could be read.")
    for v in d.ledgers:
        out.append(
            f"### Book {v.book}: {v.live} predictions, {v.made} made this week, "
            f"{v.resolved_total} resolved ({v.resolved_week} this week), "
            f"{v.unresolvable} unresolvable"
        )
        for source, fig in v.by_source:
            out.append(f"- {source}: mean excess {show(fig, cfg)}")
        out.append(
            "- "
            + (
                lead_line(v.paired, cfg)
                if v.paired
                else "Analyst picks minus the unpicked screen candidates: no pairs yet. "
                "Can't tell yet."
            )
        )
        out.append("- " + agreement_line(v.agreement, cfg))

    since = d.now.timestamp() - cfg.look_back_days * 86400
    new = [f for f in d.findings if f.known_at.timestamp() > since]
    out += ["", "## Learned this week"]
    if not new:
        out.append("- No new findings this week.")
    for f in new[: cfg.max_lines]:
        out.append(_finding_line(f, cfg))
    if len(new) > cfg.max_lines:
        out.append(f"- and {len(new) - cfg.max_lines} more (run `discovery findings`)")
    status = Counter(f.status for f in d.findings)
    out.append(
        "- Register to date: "
        + (", ".join(f"{n} {s}" for s, n in sorted(status.items())) or "empty")
        + "."
    )
    added = [f.id for f in d.findings if f.kind == "information_value"]
    out.append(
        "- Data sources that added information: "
        + (", ".join(added) if added else "none recorded yet")
        + "."
    )

    out += ["", "## Where the shortfall came from"]
    if not d.attributions:
        out.append("- No attribution could be read.")
    for a in d.attributions:
        out.append(
            f"### Book {a.book}: {a.attributed} attributed, {a.unresolved} not resolved, "
            f"{a.unattributable} without price data"
        )
        for label, fig in a.parts:
            out.append(f"- {label}: {show(fig, cfg)}")
        if not a.parts:
            out.append("- Nothing resolved to attribute yet.")
        if a.hotspots:
            out.append("- Questions for the researcher (not findings):")
            out += [f"  - {h}" for h in a.hotspots]

    out += ["", "## Open questions and data gaps"]
    items = [*d.extra_questions, *needs[1:], *d.unread, *d.data_gaps]
    out += [f"- {i}" for i in dict.fromkeys(items)] or ["- None recorded."]

    looks = max((f.looks_total for f in d.findings), default=0)
    passes = sum(1 for f in d.findings if f.kind != "null")
    out += [
        "",
        "## Machine",
        f"- {d.status_text or 'discovery status could not be read'}",
        f"- {_plural(looks, 'look')} to date, {passes} passed. At the |t| >= {cfg.bar_t:g} bar "
        f"about {chance_passes(looks, cfg.bar_t):.1f} would pass by chance alone.",
    ]
    return "\n".join(out) + "\n"


def _finding_line(f: FindingLine, cfg: NoteConfig) -> str:
    n = "n/a" if f.n_events is None else str(f.n_events)
    ni = "n/a" if f.n_independent is None else str(f.n_independent)
    return (
        f"- {f.id} [{f.status}, {f.kind}, target {f.target}] "
        f"{inert(f.statement, cfg.statement_chars)} (n_events={n}, n_independent={ni})"
    )
