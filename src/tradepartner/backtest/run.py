"""Run orchestration and refusals (backtest spec reqs 9-11, 14; plan T39).

`run_hypothesis` turns one request into one trial, in this order:

1. **Open** (one write chunk, committed on its own): migrate the store
   (`schema.init_schema`, as every writing command does), load the slug's frozen
   `Settings` (`hypothesis.load_frozen`), resolve the window (a missing end is
   the in-sample default's), read the family's holdout spends and ask
   `holdout.decide` with no gap series, then `registry.open_trial` with the kind,
   repeat mark and reasons that answer gives. The decision is pure and reads no
   market data, so it can precede the insert: the `trials` row is append-only,
   so its kind must be known when it is written. A refusal at this point
   (`refused_window`, `refused_holdout`, or `refused_gap` for `--override-gap`
   without a reason, before any gap read) is opened as `in_sample` (as `tracking` for a
   tracking run, #1923) with no holdout reason, so it never counts as a holdout
   spend. A holdout run also
   appends a `holdout_spend` owner decision.
2. **Refuse** those at once: `close_trial` in its own chunk, no `StoreProvider`
   built.
3. **Gap gate** (holdout runs): `survivorship_gap` at the window's rebalance
   closes and nothing else, then `decide` again; `refused_gap` closes the trial,
   an override the gate needed appends a `gap_override` owner decision.
4. **Run** the engine over a `StoreProvider` whose factory opens one short-lived
   read-only connection per step, at the base level and every
   `costs.sensitivity_per_side_bps` level, from the frozen `Settings`.
5. **Exit coverage** (plan T329, spec amendment #2670): while the results are in
   memory, `exit_coverage` reads `DataProvider.delisting_reasons` at the trial's data
   cutoff for the base level's `delisting_exits` and `with_exit_coverage` adds the
   `EXIT_COVERAGE_COUNTS` to that level's last rebalance row, under every policy
   (`none` included), so they are written as `trial_rebalance_counts` rows at the
   trial's last rebalance session. They sit beside the engine output, not in it: the
   engine result, the trial's vintage and every pinned digest are unchanged.
6. **Write** through `results.write_results` in one chunk; it records `failed`
   (`store changed during run`) when the data vintage at the trial's cutoff
   moved since the open (`registry.write_result`, #1232).

Any exception after the open closes the trial `failed` with the exception's type
and text as the message, and returns the formatted traceback in
`RunOutcome.error` for the caller to print, so every trial ends with a result
row unless the process dies (then it lists as `unfinished`). An exception before
the open (an unregistered slug, a synthetic trial on the real store) raises:
there is no trial yet.

**The measured cost level** (spec amendment 2026-10-18, #1792, item 2; ADR 0023
kill-ladder rung 1). `measured_cost_bps`, when given, is appended to the run's
cost `levels` for the one `engine.run`, so its metrics, equity and rebalance rows
come from the same reads as every ladder level and are stored under that
`cost_per_side_bps` (labelled `measured` by `results.metric_rows`; never in N, V,
DSR or the red flag, which read the base level only). It is refused
(`refused_measured_level`) after `holdout.decide` names the run's kind and before
`registry.open_trial`, so a misused flag writes no `trials` row and spends no
holdout: a tracking run and a holdout run refuse it (the flag is in-sample only),
`x` equal to the base or a ladder level refuses it (that row already holds the
number under the unchanged `trial_metrics` UNIQUE), and a level that is not
finite and non-negative refuses it (the engine's own level rule, surfaced before
the trial exists).

Only `write_results` compares the data vintage at the cutoff with the one recorded
at the open. A `refused_gap`, and the gap values stored with a `gap_override`, are
not compared: an ingest after the open can at worst leave a refusal that newer
data would have passed (a refusal spends nothing) or override values read from
the newer data, whose run then fails at the write. Conservative, not exact.

DuckDB allows one connection mode per file per process, so no read-only
connection is open while a write chunk runs: the provider releases its step
connection before each write.

`store_path` defaults to `settings.store.path` and the CLI never sets it; tests,
the oracle and `backtest-runner` pass a temp-file store. Registry checks always
compare against the live `settings.store.path`, so `synthetic=True` is refused on
the real store whatever path reaches it.

**Fixture marker** (strategy-lab spec, Definitions, Fixture marker, amendment
2026-10-05; plan T110). A `store_path` that is the live `settings.store.path` (by
file identity, `registry.is_real_store`) is the real store, not a copy: it keeps
the Phase 3 behaviour for its kind (the paper window's tracking trial passes it).
Any other `store_path` must carry the `store_markers` `fixture` row
(`lab_schema.has_fixture_marker`), checked before the store is migrated or any
trial opened (`registry.UnmarkedStoreRefused` otherwise), and every trial on it
is opened `synthetic=True`, so a copy of the real store can never host an
uncounted run.

**Strategy-lab rules** (strategy-lab spec req 5; plan T110). Only when the store
is lab-initialised (`lab_schema.is_lab_initialised`) does the open read the
hypothesis's lab state (a sweep variant, pre-lab, promoted) and the family rules'
`max_family_holdout_spends` into a `holdout.LabState` for `decide`; otherwise
`decide` gets `lab=None` and the Phase 3 rules apply unchanged. A variant is
`refused_variant`: a trial with that status, no provider call. A family without a
rules row (none exists once the lab migration has run) is capped at the live
`lab.max_family_holdout_spends`.

**The development boundary** (ADR 0016 point 2; data-foundation plan T142b). The open
reads `registry.development_boundary` once and passes it to the default window
(`holdout.default_in_sample_window`) and to both `decide` calls, so no in-sample run
reads a session after it and a spend lies inside the holdout; with no boundary row
every rule is as before. `Frozen.registered_on` is the family's first registration day
(`registry.family_registered_on`), so a forward holdout's tracking window may start
inside it (`holdout.tracking_start`).
"""

from __future__ import annotations

import math
import traceback
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import Any, Final, Literal, cast

import duckdb
import polars as pl

from tradepartner.backtest import engine, placebo
from tradepartner.backtest import frozen as frozen_module
from tradepartner.backtest.engine import BacktestResult, DelistingExit
from tradepartner.backtest.frozen import frozen_values
from tradepartner.backtest.holdout import (
    Decision,
    Flags,
    Frozen,
    LabState,
    Reasons,
    Window,
    decide,
    default_in_sample_window,
    gap_sessions,
)
from tradepartner.backtest.hypothesis import (
    _overlay,
    _reset_inert,
    frozen_hash_matches,
    load_frozen,
)
from tradepartner.backtest.provider import DataProvider
from tradepartner.backtest.results import hypothesis_cadence, metric_rows, write_results
from tradepartner.backtest.schedule import read_time
from tradepartner.backtest.store_provider import StoreProvider
from tradepartner.calendar import session_close
from tradepartner.cli_record import _configured_secrets, scrub_text
from tradepartner.config import ENGINE_FAMILIES, Cadence, Settings, get_settings
from tradepartner.store import lab_registry, lab_schema, registry, schema
from tradepartner.store.db import open_for_write, open_read_only

Results = dict[float, BacktestResult]
Status = Literal[
    "ok", "failed", "refused_window", "refused_holdout", "refused_gap", "refused_variant"
]

#: The owner, unless a caller (`backtest-runner`, a test) names itself.
DEFAULT_RUN_BY = "owner"


@dataclass(frozen=True)
class RunOutcome:
    """One trial's outcome. `results` are the per-level results written with an
    `ok` row, else None; `error` is the formatted traceback of the exception that
    made the trial `failed` (None for a store change, which raises nothing), for
    the caller to print. The one-line message is in `trial_results`."""

    trial_id: int
    status: Status
    results: Results | None = None
    error: str | None = None


#: The per-trial delisting exit coverage counts (plan T329), written on the base cost
#: level's last rebalance row under every policy: the booked delisting exits, those
#: with no single matching classified reason at the cutoff, and those whose matching
#: classified reason was first known after the exit's deciding read but by the cutoff
#: (informational: under the owner's 2026-10-31 rule such a reason applies).
EXIT_COVERAGE_COUNTS: Final = (
    "n_exit_coverage_exits",
    "n_exit_coverage_unknown",
    "n_exit_coverage_after_read",
)
_UNKNOWN_REASON: Final = "unknown"


def exit_coverage_counts(exits: Sequence[DelistingExit], reasons: pl.DataFrame) -> dict[str, int]:
    """`EXIT_COVERAGE_COUNTS` for `exits` from `reasons`, a `delisting_reasons` read at
    the trial's cutoff (every row `known_at <= cutoff`). An exit's reason is matched as
    the engine matches it (plan T328c): the single row whose `delisting_form` and
    `delisting_filed_at` equal the exit's and whose `delisting_exchange` is the exit's
    listing exchange. None, two or more, or an `unknown` row counts as unknown; a
    classified match with `known_at` after the exit's `read_time` counts as after-read.
    Pure."""
    by_id: dict[str, list[dict[str, Any]]] = {}
    for row in reasons.iter_rows(named=True):
        by_id.setdefault(row["security_id"], []).append(row)
    unknown = after_read = 0
    for e in exits:
        key = (e.delisting_form, e.delisting_filed_at, e.exchange)
        matched = [
            row
            for row in by_id.get(e.security_id, ())
            if None not in key
            and (row["delisting_form"], row["delisting_filed_at"], row["delisting_exchange"]) == key
        ]
        if len(matched) != 1 or matched[0]["reason"] == _UNKNOWN_REASON:
            unknown += 1
        elif matched[0]["known_at"] > e.read_time:
            after_read += 1
    return {
        "n_exit_coverage_exits": len(exits),
        "n_exit_coverage_unknown": unknown,
        "n_exit_coverage_after_read": after_read,
    }


def exit_coverage(
    provider: DataProvider, cutoff: datetime, exits: Sequence[DelistingExit]
) -> dict[str, int]:
    """`exit_coverage_counts` for `exits` over `provider.delisting_reasons(cutoff, ids)`
    for the exits' security ids; no read when there is no exit."""
    ids = sorted({e.security_id for e in exits})
    if not ids:
        return exit_coverage_counts((), pl.DataFrame())
    return exit_coverage_counts(exits, provider.delisting_reasons(cutoff, ids))


def with_exit_coverage(
    results: Mapping[float, BacktestResult], base_level: float, counts: Mapping[str, int]
) -> dict[float, BacktestResult]:
    """`results` with `counts` added to the base level's last rebalance row's counts
    (module docstring, step 5); unchanged when that level has no rebalance row. Every
    other field and level is the engine's, untouched."""
    out = dict(results)
    base = out[base_level]
    if not base.rebalances:
        return out
    last = base.rebalances[-1]
    row = replace(last, counts={**last.counts, **counts})
    out[base_level] = replace(base, rebalances=(*base.rebalances[:-1], row))
    return out


def _on_store(live: Settings, store_path: Path | str | None) -> Settings:
    """`live` with `store.path` set to `store_path` (default: unchanged), for
    the connection factories only."""
    if store_path is None:
        return live
    return type(live).model_validate(
        {**live.model_dump(), "store": {**live.store.model_dump(), "path": str(store_path)}}
    )


def _marked_copy(conn: duckdb.DuckDBPyConnection, live: Settings) -> bool:
    """Whether a `store_path` run goes on a marked fixture store (module docstring,
    "Fixture marker"): False for the real store, True for a marked store, and
    `registry.UnmarkedStoreRefused` for any other store."""
    if registry.is_real_store(conn, live):
        return False
    if not lab_schema.has_fixture_marker(conn):
        raise registry.UnmarkedStoreRefused(
            "store_path names a store that is neither settings.store.path nor a fixture "
            "store (no store_markers fixture row): a copy of the real store is refused"
        )
    return True


def _lab_state(
    conn: duckdb.DuckDBPyConnection, hypothesis: registry.HypothesisRecord, live: Settings
) -> LabState | None:
    """The hypothesis's strategy-lab inputs to `decide`, or None on a store without
    the lab tables, which keeps the Phase 3 rules (module docstring)."""
    if not lab_schema.is_lab_initialised(conn):
        return None
    hypothesis_id = hypothesis.hypothesis_id
    variant = conn.execute(
        "SELECT 1 FROM sweep_variants WHERE hypothesis_id = ? LIMIT 1", [hypothesis_id]
    ).fetchone()
    rules = lab_registry.family_rules(conn, hypothesis.family)
    return LabState(
        is_variant=variant is not None,
        is_pre_lab=lab_registry.is_pre_lab(conn, hypothesis_id),
        promoted=lab_registry.promotion_for(conn, hypothesis_id) is not None,
        max_family_holdout_spends=(
            rules.max_family_holdout_spends
            if rules is not None
            else live.lab.max_family_holdout_spends
        ),
    )


def _window(
    frozen: Frozen,
    start: date | None,
    end: date | None,
    cadence: Cadence,
    boundary: date | None = None,
) -> Window:
    default = default_in_sample_window(frozen, cadence, boundary)
    return Window(
        start if start is not None else default.start,
        end if end is not None else default.end,
    )


def _close(
    store: Settings,
    handle: registry.TrialHandle,
    status: Status,
    message: str,
    error: str | None = None,
) -> RunOutcome:
    """Close the trial with `message`, scrubbed of every configured secret at
    write time (an exception's words can carry one; #342), as `ingest._clean`
    does for run rows. `error`, the traceback, is returned, not stored; the CLI
    scrubs it when it prints it."""
    message = scrub_text(message, secrets=_configured_secrets(store))[0]
    with open_for_write(store) as conn:
        registry.close_trial(conn, handle, status, message)
    return RunOutcome(handle.trial_id, status, error=error)


def _refuse_incomplete_holdout(
    conn: duckdb.DuckDBPyConnection, slug: str, sessions: Sequence[date], now: datetime
) -> None:
    """Raise `ValueError` when a holdout spend's window reaches a rebalance session whose
    close is after `now` or after the store's last stored price session (#3328): the
    run would burn the family's exam over months that do not exist yet."""
    row = conn.execute("SELECT max(session) FROM prices_daily").fetchone()
    last_stored: date | None = row[0] if row is not None else None
    for session in sessions:
        if session_close(session) > now:
            why = f"its close is after {now.isoformat()}"
        elif last_stored is None or session > last_stored:
            why = f"the store's last price session is {last_stored}"
        else:
            continue
        raise ValueError(
            f"{slug}: refused_incomplete_holdout: the holdout window is not complete; "
            f"the first missing month is {session:%Y-%m} (rebalance {session}; {why}); "
            "no trial was opened and no holdout was spent"
        )


def _gap_values(decision: Decision, frozen: Frozen, series: dict[date, float]) -> dict[str, object]:
    """The gap at the time of an override, JSON-safe (a NaN share is stored as null)."""
    return {
        "threshold": frozen.gap_count_share_threshold,
        "count_share": {
            s.isoformat(): None if math.isnan(share) else share for s, share in series.items()
        },
        "breaches": [s.isoformat() for s, _ in decision.gap_breaches],
    }


def _refuse_measured_level(
    slug: str,
    measured_cost_bps: float,
    params: Settings,
    *,
    tracking: bool,
    decision: Decision,
) -> None:
    """Refuse `measured_cost_bps` for `slug` (`refused_measured_level`; module
    docstring, "The measured cost level") where the run or the number cannot
    take it: a tracking run, a run `holdout.decide` called a holdout (the flag is
    in-sample only), `x` equal to the base or a `costs.sensitivity_per_side_bps`
    level (that row already holds the number under the unchanged `trial_metrics`
    UNIQUE), or a level that is not finite and non-negative (the rule
    `engine._check_levels` would apply, surfaced before any trial exists). Runs
    after `holdout.decide`, so a misused flag writes no `trials` row."""
    if tracking or decision.kind == "holdout":
        kind = "tracking" if tracking else "holdout"
        raise ValueError(
            f"{slug}: refused_measured_level: a {kind} run cannot take a measured cost "
            "level; the flag is in-sample only"
        )
    if not math.isfinite(measured_cost_bps) or measured_cost_bps < 0:
        raise ValueError(
            f"{slug}: refused_measured_level: the measured cost must be finite and "
            f"non-negative, got {measured_cost_bps}"
        )
    base = params.costs.per_side_bps
    ladder = set(params.costs.sensitivity_per_side_bps)
    if measured_cost_bps == base or measured_cost_bps in ladder:
        raise ValueError(
            f"{slug}: refused_measured_level: {measured_cost_bps} bp equals the base or a "
            "ladder level, whose trial_metrics rows already hold that number"
        )


def _trial_note(frozen: Mapping[str, Any], note: str | None) -> str | None:
    """The shock tag (`placebo.shock_note`), then `; ` and the given `note`; at the
    defaults exactly the given `note`, so no stored row changes."""
    tag = placebo.shock_note(frozen)
    return "; ".join(part for part in (tag, note) if part) or None


def run_hypothesis(
    slug: str,
    start: date | None,
    end: date | None,
    flags: Flags,
    synthetic: bool = False,
    store_path: Path | str | None = None,
    *,
    reasons: Reasons | None = None,
    note: str | None = None,
    run_by: str = DEFAULT_RUN_BY,
    kind: Literal["tracking"] | None = None,
    keep_marking_frames: bool = False,
    measured_cost_bps: float | None = None,
    now: datetime | None = None,
) -> RunOutcome:
    """Run `slug`'s latest registration over `[start, end]` as one trial and return
    its `RunOutcome` (module docstring).

    `start` and `end` default to the in-sample window's, unless `kind="tracking"`
    (Phase 4 spec req 10; plan T65b), in which case both are required (there is no
    default tracking window: `paper report` names `[T_0, last completed T]` itself)
    and `holdout.decide`'s tracking rule (T53) replaces the window, holdout and gap
    rules; `flags` and `reasons` are not read, and the trial is opened `kind=tracking`,
    so it is never counted in a family's `N`, `V` or holdout spends
    (`registry.family_sharpes` and `family_holdout_spends` both filter on `trials.kind`).
    `measured_cost_bps`, when given, adds one more cost level to the same run and
    trial (module docstring, "The measured cost level"); a tracking or holdout run
    or an `x` equal to the base or a ladder level raises `ValueError` whose message
    starts `refused_measured_level`, before any trial exists.
    The outcome carries the recorded status, the results written with an `ok` row
    and, on `failed`, the formatted traceback; the one-line message is in
    `trial_results`. Raises `registry.UnknownHypothesis` for an unregistered slug,
    `registry.RealStoreRefused` for `synthetic=True` on `settings.store.path`,
    `registry.UnmarkedStoreRefused` for a `store_path` that is neither
    `settings.store.path` nor a marked fixture store, `ValueError` for a family
    outside `config.ENGINE_FAMILIES` (#1053), and
    `ValueError` for `kind="tracking"` with a missing `start` or `end`, and
    `ValueError("<slug>: refused_placebo: ...")` for a holdout or tracking run of a file
    whose frozen `strategy.placebo` is not `none` (a fake signal never spends a holdout;
    ADR 0023), all before any trial exists. The trial's `note` is the shock tag
    (`placebo.shock_note`: `placebo=<mode> seed=<n>`, `signal_delay=<d>`), then `; ` and
    the `note` given; at the defaults exactly the `note` given.

    A holdout spend whose window has a rebalance session closing after `now` (default
    the current instant) or after the store's last stored price session raises
    `ValueError("<slug>: refused_incomplete_holdout: ...")` naming the first missing
    month, before any trial exists: a forward holdout is never spent before its months
    are complete (#3328).

    A non-`none` delisting failure-return policy also refuses before opening a
    trial when Form 25 episodes are known at the data cutoff but no reason row
    is known then.

    The results keep no step's marking frame unless `keep_marking_frames` (#1417:
    nothing written reads them, and over a long daily run they grow without bound);
    only the `bt` oracle, through `BacktestResult.stitched_returns`, asks for them.
    """
    tracking = kind == "tracking"
    if tracking:
        if start is None or end is None:
            raise ValueError("a tracking run needs an explicit start and end")
        tracking_window = Window(start, end)
    reasons = reasons if reasons is not None else Reasons()
    live = get_settings()
    store = _on_store(live, store_path)
    with open_for_write(store) as conn:
        if store_path is not None and _marked_copy(conn, live):
            synthetic = True
        schema.init_schema(conn)
        hypothesis = registry.get_hypothesis(conn, slug)
        if hypothesis.family not in ENGINE_FAMILIES:
            raise ValueError(
                f"{slug!r} is in family {hypothesis.family!r}, which the engine cannot run "
                f"yet (engine families: {', '.join(ENGINE_FAMILIES)})"
            )
        params = load_frozen(conn, slug, settings=live)
        frozen = Frozen.from_hypothesis(
            hypothesis, registered_on=registry.family_registered_on(conn, hypothesis.family)
        )
        cadence = params.schedule.rebalance_cadence
        # The tracking rule does not read the boundary (ADR 0016 point 2; `holdout`).
        boundary = None if tracking else registry.boundary_date(conn)
        window = tracking_window if tracking else _window(frozen, start, end, cadence, boundary)
        spends = registry.family_holdout_spends(conn, hypothesis.family)
        lab = _lab_state(conn, hypothesis, live)
        decision = decide(
            window,
            frozen,
            flags,
            reasons,
            None,
            spends,
            tracking=tracking,
            cadence=cadence,
            lab=lab,
            boundary=boundary,
        )
        if measured_cost_bps is not None:
            _refuse_measured_level(
                slug, measured_cost_bps, params, tracking=tracking, decision=decision
            )
        shock = frozen_values(hypothesis)
        # The effective params, not `frozen_values`: a family whose `strategy` section is
        # inert stores no placebo key, but the engine reads `params.strategy` (#3322).
        if params.strategy.placebo != "none" and (tracking or decision.kind == "holdout"):
            # A fake signal never spends a holdout or feeds a tracking book (ADR 0023).
            raise ValueError(
                f"{slug}: refused_placebo: strategy.placebo is {params.strategy.placebo!r}; "
                "a placebo file runs in sample only, never on the holdout or as a tracking run"
            )
        sessions = gap_sessions(window, cadence)
        cutoff = read_time(sessions[-1], cadence) if sessions else None
        if params.backtest.delisting_failure_return != "none" and cutoff is not None:
            episodes = int(
                conn.execute(
                    "SELECT count(*) FROM delistings "
                    "WHERE form IN ('25', '25-NSE') AND known_at <= ?",
                    [cutoff],
                ).fetchall()[0][0]
            )
            if episodes:
                reason_rows = int(
                    conn.execute(
                        "SELECT count(*) FROM delisting_reasons WHERE known_at <= ?", [cutoff]
                    ).fetchall()[0][0]
                )
                if reason_rows == 0:
                    raise ValueError(
                        f"{slug}: refused_delisting_reasons: at data cutoff {cutoff.isoformat()}, "
                        f"{episodes} Form 25 episodes have 0 delisting_reasons rows; "
                        "populate delisting_reasons via the EDGAR ingest switch "
                        "for delisting reasons before running "
                        f"backtest.delisting_failure_return={params.backtest.delisting_failure_return!r}"
                    )
        refused = decision.outcome not in ("run", "needs_gap")
        holdout = decision.kind == "holdout" and not refused
        if holdout:
            _refuse_incomplete_holdout(
                conn, slug, sessions, now if now is not None else datetime.now(UTC)
            )
        # A refusal is always recorded `in_sample` (it spent nothing), whatever
        # `decision.kind` says: `refused_gap` keeps the holdout `Decision` its gate
        # started from (`holdout.decide`'s `replace(spend, outcome="refused_gap", ...)`),
        # so `decision.kind == "holdout"` there even though the run never happened.
        # A refused tracking run stays `tracking` (#1923: a tracking report never
        # leaves an `in_sample` row); N counts neither, as only `ok` trials count.
        trial_kind = (
            "tracking"
            if tracking
            else decision.kind
            if not refused and decision.kind is not None
            else "in_sample"
        )
        handle = registry.open_trial(
            conn,
            hypothesis_id=hypothesis.hypothesis_id,
            kind=trial_kind,
            start_session=window.start,
            end_session=window.end,
            data_cutoff=cutoff,
            synthetic=synthetic,
            run_by=run_by,
            holdout_repeat=holdout and decision.holdout_repeat,
            holdout_reason=decision.holdout_reason if holdout else None,
            gap_override_reason=reasons.gap_reason if holdout and flags.override_gap else None,
            note=_trial_note(shock, note),
            settings=live,
        )
        if holdout and decision.holdout_reason is not None:
            registry.record_decision(
                conn,
                kind="holdout_spend",
                reason=decision.holdout_reason,
                values={
                    "start": window.start.isoformat(),
                    "end": window.end.isoformat(),
                    "holdout_repeat": decision.holdout_repeat,
                },
                hypothesis_id=hypothesis.hypothesis_id,
                trial_id=handle.trial_id,
            )

    if refused:
        return _close(store, handle, cast(Status, decision.outcome), decision.message)
    try:
        with StoreProvider(
            partial(open_read_only, store), handle, params, refuse_forked_chains=True
        ) as provider:
            if decision.outcome == "needs_gap":
                series = {
                    s: provider.survivorship_gap(read_time(s, cadence)).count_share
                    for s in decision.gap_sessions
                }
                provider.end_step()
                decision = decide(
                    window,
                    frozen,
                    flags,
                    reasons,
                    series,
                    spends,
                    cadence=cadence,
                    lab=lab,
                    boundary=boundary,
                )
                if decision.outcome != "run":
                    return _close(store, handle, cast(Status, decision.outcome), decision.message)
                if decision.gap_override_reason is not None:
                    with open_for_write(store) as conn:
                        registry.record_decision(
                            conn,
                            kind="gap_override",
                            reason=decision.gap_override_reason,
                            values=_gap_values(decision, frozen, series),
                            hypothesis_id=hypothesis.hypothesis_id,
                            trial_id=handle.trial_id,
                        )
            levels = {params.costs.per_side_bps, *params.costs.sensitivity_per_side_bps}
            if measured_cost_bps is not None:
                levels.add(measured_cost_bps)
            results = engine.run(
                params,
                provider,
                window.start,
                window.end,
                handle,
                sorted(levels),
                family=hypothesis.family,
                keep_marking_frames=keep_marking_frames,
            )
            base_level = params.costs.per_side_bps
            if cutoff is not None:
                counts = exit_coverage(provider, cutoff, results[base_level].delisting_exits)
                results = with_exit_coverage(results, base_level, counts)
        with open_for_write(store) as conn:
            status = write_results(conn, handle, results, params)
    except Exception as exc:
        error = "".join(traceback.format_exception(exc))
        return _close(store, handle, "failed", f"{type(exc).__name__}: {exc}", error)
    if status == "ok":
        return RunOutcome(handle.trial_id, "ok", results)
    return RunOutcome(handle.trial_id, "failed")


class ReplayRefused(ValueError):
    """A replay that would not run the trial's registered parameters."""


@contextmanager
def _replay_registry(handle: registry.TrialHandle) -> Iterator[duckdb.DuckDBPyConnection]:
    """An in-memory stand-in for the registry connection `StoreProvider` checks its handle
    against: it holds the replayed trial's `trials` row (its `started_at`) and no result row,
    so the check "an open trial" passes without the replayed store being written."""
    conn = duckdb.connect(":memory:")
    try:
        conn.execute("CREATE TABLE trials (trial_id BIGINT, started_at TIMESTAMPTZ)")
        conn.execute("CREATE TABLE trial_results (trial_id BIGINT)")
        conn.execute("INSERT INTO trials VALUES (?, ?)", [handle.trial_id, handle.started_at])
        yield conn
    finally:
        conn.close()


def replay_trial(
    trial_id: int,
    store_path: Path | str,
    *,
    holdout_replay: bool = False,
    settings: Settings | None = None,
) -> list[registry.MetricRow]:
    """Run trial `trial_id` again over `store_path` and return the metric rows the run
    produces (T398; ADR 0029, `store.reproduce`). Writes nothing: no `trials`,
    `trial_results`, `trial_metrics` or lab row, no decision; the store is opened read-only.

    The trial runs as it ran: its own registration (the `hypotheses` row it names, not
    the slug's latest), its stored window and kind, its frozen parameters over the live
    settings for every other key, and the cost levels it was evaluated at (the base, the
    sensitivity ladder and any `measured` level its metrics hold). The metrics are
    `results.metric_rows`, the function `write_results` writes them with.

    `store_path` must carry the `reproduction` marker (`store.reproduce`): a copy of the
    real store made by `reproduce_trial`. `_marked_copy` is unchanged, so an unmarked copy
    of the real store is still refused for every other caller
    (`registry.UnmarkedStoreRefused` here too). A holdout trial raises `ValueError`
    unless `holdout_replay`: the replay spends no holdout, but a caller must say it is
    replaying one."""
    from tradepartner.store import reproduce

    live = settings if settings is not None else get_settings()
    store = _on_store(live, store_path)
    with open_read_only(store) as conn:
        if not reproduce.has_reproduction_marker(conn):
            raise registry.UnmarkedStoreRefused(
                "replay_trial runs only on a store carrying the reproduction marker "
                "(store.reproduce.reproduce_trial makes one)"
            )
        facts = reproduce.read_trial(conn, trial_id)
        if facts.kind == "holdout" and not holdout_replay:
            raise ValueError(f"trial {trial_id} is a holdout trial; a holdout replay is explicit")
        hypothesis = registry.get_hypothesis_by_id(conn, facts.hypothesis_id)
        if hypothesis.family not in ENGINE_FAMILIES:
            raise ValueError(f"{hypothesis.slug!r} is in family {hypothesis.family!r}, not run")
        params = _overlay(
            _reset_inert(live, frozen_module.inert_sections(hypothesis.family)),
            frozen_values(hypothesis),
        )
        if not frozen_hash_matches(params, hypothesis.params_sha256, family=hypothesis.family):
            # The values this replay would run hash to something other than what the
            # registration recorded: the stored parameters were changed.
            raise ReplayRefused(
                f"hypothesis {hypothesis.slug!r}: the frozen parameters to run do not hash to "
                f"the registered {hypothesis.params_sha256}; the replay is refused"
            )
        measured = reproduce.stored_measured_levels(conn, trial_id)
        handle = registry._issue_handle(
            trial_id=trial_id,
            hypothesis_id=hypothesis.hypothesis_id,
            family=hypothesis.family,
            params_sha256=hypothesis.params_sha256,
            kind=facts.kind,
            synthetic=facts.synthetic,
            started_at=facts.started_at,
            store_max_ingested_at=facts.store_max_ingested_at,
            detail_level=registry.DETAIL_LEVEL_FULL,
            data_vintage=facts.data_vintage,
            database=None,
            start_session=facts.start_session,
            end_session=facts.end_session,
            data_cutoff=facts.data_cutoff,
            holdout_start=hypothesis.holdout_start,
        )
        cadence = hypothesis_cadence(conn, handle)
    levels = {params.costs.per_side_bps, *params.costs.sensitivity_per_side_bps, *measured}
    with (
        _replay_registry(handle) as stub,
        StoreProvider(
            partial(open_read_only, store),
            handle,
            params,
            registry_connect=lambda: _borrowed(stub),
            refuse_forked_chains=True,
        ) as provider,
    ):
        results = engine.run(
            params,
            provider,
            facts.start_session,
            facts.end_session,
            handle,
            sorted(levels),
            family=hypothesis.family,
            keep_marking_frames=False,
        )
    # A replay recomputes a stored trial by design, so its handle is not spent.
    engine.release_handle(handle)
    return metric_rows(results, params, cadence=cadence, family=hypothesis.family)


@contextmanager
def _borrowed(conn: duckdb.DuckDBPyConnection) -> Iterator[duckdb.DuckDBPyConnection]:
    """`conn` for one `with`, left open (it belongs to the caller)."""
    yield conn
