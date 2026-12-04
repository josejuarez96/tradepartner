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
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache
from statistics import NormalDist

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from tradepartner.picks.journal_risk import InvestedReturn
from tradepartner.picks.ledger import Prediction, cluster_labels, clustered_se, inert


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

    def crit(self, n_clusters: int) -> float | None:
        """The two-sided critical value of the interval for `n_clusters` independent
        clusters: Student's t with n_clusters - 1 degrees of freedom (the normal value would
        be too narrow with few clusters). None below two clusters."""
        if n_clusters < 2:
            return None
        return t_quantile((1 + self.interval_level) / 2, n_clusters - 1)


def _t_cdf(x: float, df: int) -> float:
    """Student's t CDF for x >= 0 by Simpson integration of the density."""
    c = math.exp(math.lgamma((df + 1) / 2) - math.lgamma(df / 2)) / math.sqrt(df * math.pi)
    steps = max(2000, int(x * 100) // 2 * 2)

    def pdf(u: float) -> float:
        return float(c * (1 + u * u / df) ** (-(df + 1) / 2))

    h = x / steps
    acc = pdf(0.0) + pdf(x) + sum((4 if i % 2 else 2) * pdf(i * h) for i in range(1, steps))
    return 0.5 + acc * h / 3


@lru_cache(maxsize=256)
def t_quantile(p: float, df: int) -> float:
    """Upper quantile of Student's t (p > 0.5) by bisection; the normal's for df > 200."""
    if df > 200:
        return NormalDist().inv_cdf(p)
    lo, hi = 0.0, 1e3
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if _t_cdf(mid, df) < p else (lo, mid)
    return (lo + hi) / 2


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
    half = (cfg.crit(f.n_independent) or 0.0) * f.se
    return (
        f"{f.mean:{spec}} ({cfg.interval_level:.0%} interval {f.mean - half:{spec}} to "
        f"{f.mean + half:{spec}}; {counts})"
    )


@dataclass(frozen=True)
class Paired:
    """The ledger's paired difference: analyst picks minus the unpicked screen candidates
    over the same (screen, date) cells. `n_independent` is the number of independent clusters
    among the rows used (the ledger's dependence rule), not the number of dates."""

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
        f"n_independent={p.n_independent}"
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
    crit = cfg.crit(p.n_independent)
    if crit is None:
        return (
            f"{head}: {p.diff:+.4f}, no interval (fewer than two independent clusters; "
            f"{counts}). Can't tell yet."
        )
    half = crit * p.se
    interval = f"{cfg.interval_level:.0%} interval {p.diff - half:+.4f} to {p.diff + half:+.4f}"
    base = f"{head}: {p.diff:+.4f} ({interval}; {counts})."
    # few clusters need more than 2 standard errors: the bar is the larger of the two
    bar = max(cfg.tell_se, crit)
    if abs(p.diff) < bar * p.se:
        return f"{base} Can't tell yet: the gap is under {bar:.1f} standard errors."
    word = "ahead of" if p.diff > 0 else "behind"
    return (
        f"{base} The analyst is {word} the unpicked candidates by more than "
        f"{bar:.1f} standard errors."
    )


@dataclass(frozen=True)
class Agreement:
    """Names the analyst drafted and how many the skeptic kept; `rate` is the kept share as a
    figure (1 for a kept name, 0 for a cut) with its cluster-robust interval."""

    kept: int
    cut: int
    rate: Figure


def figure_of(preds: Sequence[Prediction], values: Sequence[float]) -> Figure:
    """Mean of `values` (one per prediction) with the ledger's cluster-robust se and its
    independent-cluster count."""
    n = len(values)
    if n == 0:
        return Figure(0, 0, 0.0, None)
    labels = cluster_labels(preds)
    span: dict[object, tuple[int, int]] = {}
    for p, lab in zip(preds, labels, strict=True):
        o = p.asof.toordinal()
        lo, hi = span.get(lab, (o, o))
        span[lab] = (min(lo, o), max(hi, o))
    reach = max(p.horizon for p in preds) * 7 // 5 + 1
    return Figure(n, len(set(labels)), sum(values) / n, clustered_se(values, labels, span, reach))


def agreement_line(a: Agreement, cfg: NoteConfig) -> str:
    """Agreement between the analyst and the skeptic, said as agreement."""
    total = a.kept + a.cut
    if total == 0:
        return "Analyst and skeptic agreement: no drafted names recorded yet."
    return (
        f"Analyst and skeptic agreement: the skeptic kept {a.kept} of {total} drafted names, "
        f"rate {show(a.rate, cfg, '.1%')}. That is how often two agents agree, not how often "
        "either is right."
    )


@dataclass(frozen=True)
class BookLine:
    """One book against SPY: the scoreboard sentence, its detail and the switch state."""

    book: str
    sentence: str
    detail: str
    switch: str
    #: the return on invested capital beside SPY on the same capital (empty when unread)
    invested: str = ""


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
    engine: str = "explore"


@dataclass(frozen=True)
class RiskView:
    """The latest stored list's risk split: concentration under the listed weights versus
    under forecast risk (daily bars, as known at the list time)."""

    list_date: date
    n_names: int
    top_weight: tuple[str, float]
    top_risk: tuple[str, float]
    eff_names_weight: float
    eff_names_risk: float
    basis: str  # "sample correlations" or "zero correlations"


@dataclass(frozen=True)
class ManagementView:
    """One book's management journal as known at the run time (#3870)."""

    book: str
    risk: RiskView | None
    #: (reason code, this week, total)
    interventions: tuple[tuple[str, int, int], ...]
    paths: int
    path_dates: int
    median_mae: float | None
    median_mfe: float | None
    median_vol: float | None
    #: implementation shortfall (#3887): clean measured orders, the rest (unmeasured, or left
    #: out of the medians: an older list, a dividend in the window), and the median
    #: overnight, execution and missed-exposure parts in basis points; the account measured
    shortfalls: int = 0
    unmeasured: int = 0
    shortfall_bps: tuple[float | None, float | None, float | None] = (None, None, None)
    account: str = ""
    #: exits by class (stated_condition, aged_out, ...), to date
    exits: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class NoteData:
    """Everything the note says, gathered by the edge (all as known at `now`)."""

    now: datetime
    session: date
    books: tuple[BookLine, ...] = ()
    #: books found whose list has no close since entry yet, as (book id, its list's date)
    pending_books: tuple[tuple[str, date], ...] = ()
    ledgers: tuple[LedgerView, ...] = ()
    attributions: tuple[AttributionView, ...] = ()
    management: tuple[ManagementView, ...] = ()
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


def _tok(text: str) -> str:
    """A short identifier made safe to print: anything but letters, digits, `_`, `-` and `.`
    becomes `?`, and it is cut at 24 characters."""
    return re.sub(r"[^\w.-]", "?", text)[:24]


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def first_line(d: NoteData, cfg: NoteConfig) -> str:
    """One sentence on what changed this week."""
    since = d.now.timestamp() - cfg.look_back_days * 86400
    new = [f for f in d.findings if f.known_at.timestamp() > since]
    passed = sum(1 for f in new if f.kind != "null" and f.engine == "explore")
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
            label = (
                "Account return as scored (lists simulated at the open, after costs, "
                "equity over start cash)"
            )
            out += [f"- {label}: {b.sentence}"]
            if b.invested:
                out.append(f"  - {b.invested}")
            out += [f"  - {b.detail}", f"  - Switch: {b.switch}"]
    elif not d.pending_books:
        out.append("- No book scoreboard could be read.")
    for book, day in d.pending_books:
        out.append(f"- Book {book}: list {day} started; no close since entry yet")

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

    out += ["", "## Management", *management_lines(d, cfg)]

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
    # a suspect or superseded finding is not current knowledge (#3873)
    added = [
        _tok(f.id)
        for f in d.findings
        if f.kind == "information_value" and f.status not in ("suspect", "superseded")
    ]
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

    # a look count belongs to its engine's log: sum the latest of each, never mix them
    looks = sum(
        max(f.looks_total for f in d.findings if f.engine == e)
        for e in {f.engine for f in d.findings}
    )
    passes = sum(1 for f in d.findings if f.kind != "null" and f.engine == "explore")
    out += [
        "",
        "## Machine",
        f"- {d.status_text or 'discovery status could not be read'}",
        f"- {_plural(looks, 'look')} to date, {passes} passed. At the |t| >= {cfg.bar_t:g} bar "
        f"about {chance_passes(looks, cfg.bar_t):.1f} would pass by chance alone.",
    ]
    return "\n".join(out) + "\n"


def management_lines(d: NoteData, cfg: NoteConfig) -> list[str]:
    """The management section: risk concentration under the listed weights, the median trade
    path of resolved predictions, and the interventions by reason. Daily bars only."""
    if not d.management:
        return ["- No management journal could be read."]
    out = [
        "- How positions were managed, beside what was predicted. Daily bars only: the worst "
        "and best close say nothing about the order of moves inside a session."
    ]
    for m in d.management:
        out.append(f"### Book {m.book}")
        if m.risk is None:
            out.append("- Risk at the last list: not recorded yet.")
        else:
            r = m.risk
            out.append(
                f"- Risk at the {r.list_date} list ({r.n_names} names, {r.basis}): the biggest "
                f"weight is {_tok(r.top_weight[0])} at {r.top_weight[1]:.1%} of gross; the biggest "
                f"risk is {_tok(r.top_risk[0])} at {r.top_risk[1]:.1%} of book variance "
                f"(absolute contribution). "
                f"Effective names by weight {r.eff_names_weight:.1f}, by risk "
                f"{r.eff_names_risk:.1f}."
            )
        if m.paths < cfg.min_group_n:
            out.append(
                f"- Trade path of resolved predictions: held back (n={m.paths}, "
                f"n_dates={m.path_dates}; under the display floor of {cfg.min_group_n})."
            )
        else:
            out.append(
                f"- Trade path of {m.paths} resolved predictions ({m.path_dates} entry dates): "
                f"median worst close {_pct(m.median_mae)}, median best close {_pct(m.median_mfe)}, "
                f"median realized daily volatility {_pct(m.median_vol, signed=False)}."
            )
        if m.interventions:
            out.append(
                "- Interventions by reason (this week / to date): "
                + ", ".join(f"{_tok(c)} {w}/{n}" for c, w, n in m.interventions)
                + "."
            )
        else:
            out.append("- Interventions: none recorded.")
        out += _execution_lines(m, cfg)
    return out


def _bps(x: float | None) -> str:
    return "n/a" if x is None else f"{x:+.1f} bp"


def _execution_lines(m: ManagementView, cfg: NoteConfig) -> list[str]:
    """Implementation shortfall and how exits happened (#3887), behind the display floor."""
    out: list[str] = []
    paper = (
        " Paper fills: no impact, queue or price improvement modelled."
        if (m.account == "paper")
        else ""
    )
    unmeasured = f", {m.unmeasured} unmeasured or left out" if m.unmeasured else ""
    if m.shortfalls < cfg.min_group_n:
        if m.shortfalls or m.unmeasured:
            out.append(
                f"- Implementation shortfall to date: held back (n={m.shortfalls}{unmeasured}; "
                f"under the display floor of {cfg.min_group_n})."
            )
    else:
        o, e, x = m.shortfall_bps
        out.append(
            f"- Implementation shortfall to date, median per order (n={m.shortfalls}{unmeasured}), "
            f"positive is a cost: overnight delay {_bps(o)}, execution {_bps(e)}, missed "
            f"exposure {_bps(x)} of the intended size at the decision close.{paper}"
        )
    if m.exits:
        out.append(
            "- Exits to date by class: " + ", ".join(f"{_tok(k)} {n}" for k, n in m.exits) + "."
        )
    return out


def _pct(x: float | None, signed: bool = True) -> str:
    return "n/a" if x is None else (f"{x:+.1%}" if signed else f"{x:.1%}")


def invested_line(r: InvestedReturn) -> str:
    """The return on invested capital beside SPY held on the same capital."""
    return (
        f"Return on invested capital, {r.first} to {r.last} ({r.intervals} snapshot intervals, "
        f"average capital ${r.avg_gross:,.0f}, the larger of each interval's opening and "
        f"closing gross): book {r.book_return:+.2%} (P&L ${r.pnl:+,.0f}), "
        f"SPY on the same capital {r.spy_return:+.2%} (${r.spy_pnl:+,.0f}), difference "
        f"{r.book_return - r.spy_return:+.2%}. Price return, from the book's own fills "
        "in the journal's snapshots; "
        "a short window is a gauge, not evidence."
    )


def _finding_line(f: FindingLine, cfg: NoteConfig) -> str:
    n = "n/a" if f.n_events is None else str(f.n_events)
    ni = "n/a" if f.n_independent is None else str(f.n_independent)
    return (
        f"- {_tok(f.id)} [{_tok(f.status)}, {_tok(f.kind)}, target {_tok(f.target)}, "
        f"{_tok(f.engine)}] "
        f"{inert(f.statement, cfg.statement_chars)} (n_events={n}, n_independent={ni})"
    )
