"""Frozen-key defaults, `frozen_values` and the fingerprint (strategy-lab spec
Definitions "Frozen-key defaults", "Fingerprint"; backtest spec decision 13).

A leaf module: it imports `config` only and nothing under `store/`, so the store
modules can import it without a cycle (`backtest/hypothesis.py` imports
`store.registry`).

**The defaults table** `FROZEN_KEY_DEFAULTS` lists every frozen key added after the
lab's baseline (`LAB_BASELINE_FROZEN_KEYS`, the frozen set as it stood before the lab)
with the default that reproduces the old behaviour and the schema version current when
it landed. It is append-only and immutable: an edited default would move every pre-lab
run and every stored fingerprint. `frozen_values(record)` overlays those defaults on a
registration's stored `params` for every key the stored set lacks, at the stored hash,
so a registration is never re-registered when a key lands.

**The canonical frozen set** leaves out every table key whose value is its default (in
the same JSON form, so `True`, `1` and `1.0` differ), except the keys of the family's
own signal section, which are always kept unless the key is a
`POST_REGISTRATION_OWN_KEYS` member (backtest spec amendment #1358, item 3), and every
`CANONICAL_EXCLUDED_KEYS` member (the risk-free keys) whatever its value (#2011); **the
fingerprint** hashes the keys that decide what a run computes through that set, so a
table entry added later changes neither.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from hashlib import sha256
from typing import Any, Final, Protocol

from tradepartner.config import FAMILIES, HypothesisFamily
from tradepartner.config import FAMILY_SIGNAL_SECTIONS as _CONFIG_FAMILY_SIGNAL_SECTIONS

#: (key, behaviour-preserving default in JSON form, schema version when it landed).
#: Append-only; every entry is pinned by value in `tests/backtest/test_frozen_defaults.py`.
FROZEN_KEY_DEFAULTS: Final[tuple[tuple[str, Any, int], ...]] = (
    ("schedule.rebalance_cadence", "month_end", 12),
    ("schedule.signal_anchor", "month_end", 12),
    # The `profitability` family (backtest spec amendment #720, T85), at B3's values.
    ("profitability.basis", "gross", 12),
    ("profitability.annual_period_days", [350, 380], 12),
    ("profitability.max_fact_age_days", 548, 12),
    ("profitability.exclude_sic_ranges", [[6000, 6999]], 12),
    ("profitability.include_derived", True, 12),
    ("profitability.top_fraction", 0.10, 12),
    ("profitability.weighting", "equal", 12),
    # The stale-listing rule (ADR 0003 amendment #1199): a `gap.*` key that measures the
    # store, not the strategy, enters at its real default, so H1 reads 63 too (owner,
    # 2026-10-07; strategy-lab spec Definitions, "Frozen-key defaults").
    ("gap.stale_listing_sessions", 63, 16),
    # The `combined` family's construction keys (hypothesis backlog B4; ADR 0014 point 6,
    # T130). `strategy.*` and `profitability.*` are its listed sections too, but their
    # table entries already exist above.
    ("combined.top_fraction", 0.10, 16),
    ("combined.weighting", "equal", 16),
    # B10's share-turnover screen (backtest spec amendment #1358, T165): 1.0 is no screen.
    # A post-registration own-section key, so it is in `POST_REGISTRATION_OWN_KEYS` below.
    ("strategy.turnover_top_fraction", 1.0, 19),
    # The risk-free series from the store (backtest spec amendment #1498, T170b). None
    # enters the fingerprint (`_FINGERPRINT_KEYS`) or any canonical set, whatever the value
    # (`CANONICAL_EXCLUDED_KEYS`, #2011); the table entry for the source stays `constant`
    # after T170d flipped the live default to `store`.
    ("metrics.risk_free_source", "constant", 28),
    ("metrics.risk_free_series", "DTB3", 28),
    ("metrics.risk_free_basis", "discount", 28),
    # T209a: hold mode and the no-trade band (backtest spec amendment #1731).
    ("strategy.hold_sessions", 1, 28),
    ("strategy.hold_target_names", 0, 28),
    ("strategy.rebalance_band", 0.0, 28),
    # The universe's rule 8 ranking (ADR 0023 D4, T212): `cap` is today's rule, so no stored
    # fingerprint moves. A forward book registers `dollar_volume`.
    ("universe.rank_by", "cap", 28),
    # T217: the kill ladder's rung-4 delay and rung-5 placebo (ADR 0023, backtest spec
    # amendment #1820). Each default reproduces today's run; the config guard refuses a
    # non-default value until T217c wires the engine.
    ("strategy.signal_delay_sessions", 0, 29),
    ("strategy.placebo", "none", 29),
    ("strategy.placebo_seed", 0, 29),
    # T210: the pure cost terms (backtest spec amendment #1792). `spread_bps` and
    # `impact_coeff` are fingerprint keys that may rise above a family's rules; `adv_sessions`
    # must equal the rules' value. All three are post-registration cost keys: not required of
    # a file or fixed block, frozen at their table default when absent, never from live
    # Settings, and outside the promotion identity.
    ("costs.spread_bps", 0.0, 29),
    ("costs.impact_coeff", 0.0, 29),
    ("costs.adv_sessions", 20, 29),
    # T187: the successor-chain keys (#821), ingest and health only; at their defaults no
    # stored canonical set or fingerprint moves.
    ("master.chains", [], 31),
    ("master.chains_dismissed", [], 31),
    ("master.chain_window_sessions", 65, 31),
    ("master.chain_max_price_ratio", 1.15, 31),
    # T211c: the opt-in `adjust.apply_spin_offs` (backtest spec amendment #1894).
    # A post-registration key: frozen at `false` when absent, never from live
    # Settings, and outside the promotion identity.
    ("adjust.apply_spin_offs", False, 31),
    # T238: the `momentum` buy/hold buffer (backtest spec amendment #657). 0.0 is no
    # buffer, so no stored canonical set or fingerprint moves; a post-registration own key.
    ("strategy.hold_top_fraction", 0.0, 34),
    # T219: the signed-book section (backtest spec amendment #1872, item 1). A section
    # listed by no family, so each key is left out of the canonical set and the
    # fingerprint at its default and no stored registration moves; every key is in
    # `POST_REGISTRATION_PORTFOLIO_KEYS` below.
    ("portfolio.side", "long_only", 34),
    ("portfolio.gross_exposure", 1.0, 34),
    ("portfolio.net_exposure", 1.0, 34),
    ("portfolio.short_min_price", 5.0, 34),
    ("portfolio.short_cover_weight", 0.10, 34),
    # T221: the declared borrow fee and its sensitivity rates (backtest spec amendment
    # #1872, item 6). Post-registration cost keys: not required of a file, frozen at these
    # defaults when absent, never from live Settings, outside the promotion identity. At
    # 0.0 and [] no stored canonical set or fingerprint moves.
    ("costs.borrow_bps_per_year", 0.0, 34),
    ("costs.borrow_sensitivity_bps", [], 34),
    # T328a: the delisting failure-return policy (data-foundation spec amendment #2670,
    # req 2). A post-registration key (`POST_REGISTRATION_BACKTEST_KEYS`): at `none` no
    # stored canonical set or fingerprint moves; another value is a new fingerprint.
    ("backtest.delisting_failure_return", "none", 45),
    # #3055: rule 7's split dating (a post-split count dated before the ex-date). `false`
    # is today's rule, so no stored canonical set or fingerprint moves.
    ("universe.shares_split_dating", False, 46),
    # #3076 (#3053 item 6): rule 1's issuer-class exclusion. `[]` is the rule before it,
    # so no stored canonical set or fingerprint moves; the live default excludes BDCs,
    # MLPs and foreign filers, so a new registration that leaves the key out freezes that
    # and is a new fingerprint. A universe key, so a family's rules fix it (`[]` for a
    # family registered before it).
    ("universe.exclude_issuer_classes", [], 48),
    # T414: the `irrx` family (backtest spec amendment 2026-11-16, #3504, item 11), at the
    # amendment's values. Its signal section, listed by that family alone, so every key is
    # inert for the others and is kept whole in an `irrx` canonical set.
    ("irrx.lookback_sessions", 21, 49),
    ("irrx.min_kept_sessions", 15, 49),
    ("irrx.announce_post_sessions", 2, 49),
    ("irrx.event_form", "8-K", 49),
    ("irrx.event_item", "2.02", 49),
    ("irrx.event_coverage_sessions", 126, 49),
    ("irrx.dissemination_cutoff", "17:30", 49),
    ("irrx.industry_digits", 2, 49),
    ("irrx.min_industry_names", 5, 49),
    ("irrx.min_dollar_volume", 200000000.0, 49),
    ("irrx.adv_sessions", 63, 49),
    ("irrx.min_adv_bars", 42, 49),
    ("irrx.top_fraction", 0.20, 49),
    ("irrx.weighting", "equal", 49),
    ("irrx.signal_total_return", True, 49),
    ("external.path", "", 49),
    ("external.sha256", "", 49),
    ("external.row_count", 0, 49),
    ("external.top_fraction", 1.0, 49),
    ("external.weighting", "equal", 49),
    # #3961: opt-in portfolio construction. 0.0 / equal are today's book, so each key is
    # left out of the canonical set and the fingerprint at its default (post-registration
    # `portfolio.*` keys below).
    ("portfolio.max_weight", 0.0, 49),
    ("portfolio.sizing", "equal", 49),
    ("portfolio.vol_lookback_sessions", 63, 49),
)

#: Keys added to a family's own listed section **after** that family's first
#: registration (backtest spec amendment #1358, item 3; decision 13 amended). Unlike the
#: keys a family registered with, each is left out of the canonical set and the
#: fingerprint at its `FROZEN_KEY_DEFAULTS` default even in an own section, and is not a
#: required key of a file or a sweep's fixed block, so no stored fingerprint moves when
#: it lands. A key enters in the same PR as its table entry. Append-only: removing a
#: member would put the key back into every stored set at its default; pinned by value
#: in `tests/backtest/test_frozen_defaults.py`.
POST_REGISTRATION_OWN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "strategy.turnover_top_fraction",
        "strategy.hold_sessions",
        "strategy.hold_target_names",
        "strategy.rebalance_band",
        "strategy.signal_delay_sessions",
        "strategy.placebo",
        "strategy.placebo_seed",
        "strategy.hold_top_fraction",
    }
)

#: T210's three post-registration `costs.*` keys (backtest spec amendment #1792): not
#: required of a file or a fixed block; frozen at their `FROZEN_KEY_DEFAULTS` default when
#: absent; never from live `Settings`; outside the promotion identity. Disjoint from
#: `POST_REGISTRATION_OWN_KEYS` and from `LAB_BASELINE_FROZEN_KEYS`.
POST_REGISTRATION_COST_KEYS: Final[frozenset[str]] = frozenset(
    {
        "costs.spread_bps",
        "costs.impact_coeff",
        "costs.adv_sessions",
        "costs.borrow_bps_per_year",
        "costs.borrow_sensitivity_bps",
    }
)

#: T211c: the opt-in `adjust.apply_spin_offs` (backtest spec amendment #1894). A
#: post-registration key like `POST_REGISTRATION_COST_KEYS`, not in its own section.
POST_REGISTRATION_ADJUST_KEYS: Final[frozenset[str]] = frozenset({"adjust.apply_spin_offs"})

#: T328a: the delisting failure-return policy (data-foundation spec amendment #2670,
#: req 2). Post-registration like `POST_REGISTRATION_ADJUST_KEYS`: not required of a file
#: or a fixed block, frozen at `none` when absent, never from live `Settings`, a
#: fingerprint key outside the promotion identity. Pinned by value in
#: `tests/backtest/test_frozen_defaults.py`.
POST_REGISTRATION_BACKTEST_KEYS: Final[frozenset[str]] = frozenset(
    {"backtest.delisting_failure_return"}
)

#: T219: the five `portfolio.*` keys (backtest spec amendment #1872, item 1). A
#: post-registration set beside `POST_REGISTRATION_COST_KEYS`, for a section listed by no
#: family: not required of a file or a sweep's fixed block, frozen at their table default
#: when absent, never from live `Settings`. Disjoint from the other post-registration sets
#: and from `LAB_BASELINE_FROZEN_KEYS`. Pinned by value in
#: `tests/backtest/test_frozen_defaults.py`.
POST_REGISTRATION_PORTFOLIO_KEYS: Final[frozenset[str]] = frozenset(
    {
        "portfolio.side",
        "portfolio.gross_exposure",
        "portfolio.net_exposure",
        "portfolio.short_min_price",
        "portfolio.short_cover_weight",
        "portfolio.max_weight",
        "portfolio.sizing",
        "portfolio.vol_lookback_sessions",
    }
)

#: Frozen keys left out of every canonical frozen set (and so of the fingerprint, the
#: canonical-set hash and the V pair key) **whatever their value** (owner decision (a),
#: #2011, T170d). Under `backtest.cash_rate = 0.0` the risk-free series changes only the
#: excess-return metrics; under `backtest.cash_rate = store` the series and basis also
#: set the cash accrual, so equity moves while the pair does not (owner question #2085).
#: Keeping them out lets the live default flip to `store` without moving H1's, B3's or
#: the TWIN's pins. The keys stay frozen: `params` and `params_sha256` still carry them,
#: and `load_frozen` still runs a registration at its stored source.
CANONICAL_EXCLUDED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "metrics.risk_free_source",
        "metrics.risk_free_series",
        "metrics.risk_free_basis",
    }
)

#: `costs.*` keys a ruled family's file may set higher than its rules' value (a cost
#: assumption may only get harsher), as `costs.per_side_bps` may; `adv_sessions` is not
#: one: it must equal the rules' value.
HIGHER_ALLOWED_COST_KEYS: Final[frozenset[str]] = frozenset(
    {
        "costs.per_side_bps",
        "costs.spread_bps",
        "costs.impact_coeff",
        "costs.borrow_bps_per_year",
    }
)

#: The frozen key set before the lab (`frozen_keys()` on 2026-10-05, schema version 12).
#: Every frozen key outside it needs a `FROZEN_KEY_DEFAULTS` entry.
LAB_BASELINE_FROZEN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "strategy.formation_months",
        "strategy.skip_months",
        "strategy.top_fraction",
        "strategy.weighting",
        "strategy.signal_total_return",
        "universe.security_types",
        "universe.exchanges",
        "universe.exclude_sic_ranges",
        "universe.min_price",
        "universe.liquidity_rule_enabled",
        "universe.min_median_dollar_volume",
        "universe.liquidity_window",
        "universe.min_history_months",
        "universe.max_shares_age_days",
        "universe.max_shares_ratio",
        "universe.accepted_shares_facts",
        "universe.top_n_by_cap",
        "universe.max_jump_ratio",
        "universe.min_jump_ratio",
        "universe.accepted_price_jumps",
        "universe.accepted_same_day_pairs",
        "costs.per_side_bps",
        "costs.commission_per_share",
        "costs.commission_per_order",
        "costs.sensitivity_per_side_bps",
        "backtest.initial_capital",
        "backtest.cash_rate",
        "backtest.delisting_exit",
        "backtest.stale_exit_sessions",
        "adjust.max_prior_close_gap_sessions",
        "adjust.max_dividend_to_prior_close",
        "master.transfer_window_sessions",
        "master.reorganisation_window_sessions",
        "master.snapshot_relisting_lag_days",
        "master.issuer_forms",
        "master.static_columns",
        "master.keep_successors",
        "gap.missing_tail_sessions",
        "gap.count_share_threshold",
        "holdout.start",
        "holdout.end",
        "metrics.risk_free_rate",
        "metrics.red_flag_excess_cagr_pp",
        "execution.fill_price",
        "benchmarks",
        "alpaca.historical_feed",
    }
)

#: Each family's own signal section: kept whole in the canonical set and the
#: fingerprint, never left out as default-valued (backtest spec decision 13). Re-exported
#: from `config.FAMILY_SIGNAL_SECTIONS` (ADR 0014 point 2, T128) so callers that already
#: import it from here keep working; `inert_sections` and `fingerprint` below use the
#: full `FAMILIES[family].sections` tuple instead, which is `(signal_section,)` for every
#: family today.
FAMILY_SIGNAL_SECTIONS: Final[dict[HypothesisFamily, str]] = dict(_CONFIG_FAMILY_SIGNAL_SECTIONS)

#: Single keys the fingerprint reads besides the sections below (spec "Fingerprint").
#: The `portfolio.*` keys (T219, spec amendment #1872) are here under the #1792 rules: a
#: long/short variant is a new hypothesis identity, so a non-default value must move the
#: fingerprint while a long-only book (every key at its default) leaves it unchanged.
_FINGERPRINT_KEYS: Final = (
    "execution.fill_price",
    "costs.per_side_bps",
    "costs.spread_bps",
    "costs.impact_coeff",
    "costs.adv_sessions",
    "costs.borrow_bps_per_year",
    "costs.borrow_sensitivity_bps",
    "holdout.start",
    "holdout.end",
    "adjust.apply_spin_offs",
    "backtest.delisting_failure_return",
    "portfolio.side",
    "portfolio.gross_exposure",
    "portfolio.net_exposure",
    "portfolio.short_min_price",
    "portfolio.short_cover_weight",
    "portfolio.max_weight",
    "portfolio.sizing",
    "portfolio.vol_lookback_sessions",
)
_FINGERPRINT_SECTIONS: Final = ("schedule", "universe")


class _HasParams(Protocol):
    @property
    def params(self) -> Mapping[str, Any]: ...

    @property
    def family(self) -> str: ...


def _defaults() -> dict[str, Any]:
    return {key: default for key, default, _version in FROZEN_KEY_DEFAULTS}


def frozen_values(record: _HasParams) -> dict[str, Any]:
    """A registration's stored `params` with each table default overlaid for every key
    the stored set lacks, outside the family's inert sections. The one accessor every
    reader of frozen values goes through."""
    return _overlay_defaults(record.params, record.family)


def _overlay_defaults(params: Mapping[str, Any], family: str) -> dict[str, Any]:
    inert = inert_sections(family)
    values = dict(params)
    for key, default in _defaults().items():
        if _section(key) not in inert:
            values.setdefault(key, default)
    return values


def _section(key: str) -> str:
    return key.partition(".")[0]


def _own_sections(family: str) -> frozenset[str]:
    """The sections `family` lists in `FAMILIES` (ADR 0014 point 2): its own signal
    section first, then any other family's section its signal reads. Raises `KeyError`
    for an unlisted family instead of inheriting momentum's identity."""
    return frozenset(FAMILIES[family].sections)  # type: ignore[index]


def _all_sections() -> frozenset[str]:
    """Every section listed by any family in `FAMILIES`."""
    return frozenset(section for spec in FAMILIES.values() for section in spec.sections)


def inert_sections(family: str) -> frozenset[str]:
    """The sections `family` does not list: never stored, overlaid, hashed or
    fingerprinted for a `family` registration. Raises `KeyError` for an unlisted family
    (ADR 0014 point 2: the momentum fallback goes)."""
    return _all_sections() - _own_sections(family)


def canonical_frozen_set(params: Mapping[str, Any], family: str) -> dict[str, Any]:
    """`params` read through the defaults, with every table key at its default left out,
    except the keys of `family`'s own listed sections, which are always kept (but a
    `POST_REGISTRATION_OWN_KEYS` member at its default is left out there too), and with
    the sections `family` does not list left out whole. A `CANONICAL_EXCLUDED_KEYS`
    member is left out whatever its value."""
    own = _own_sections(family)
    inert = _all_sections() - own
    defaults = _defaults()

    def dropped(key: str, value: Any) -> bool:
        if key in CANONICAL_EXCLUDED_KEYS:
            return True
        if key not in defaults or not is_default(value, defaults[key]):
            return False
        return _section(key) not in own or key in POST_REGISTRATION_OWN_KEYS

    return {
        key: value
        for key, value in _overlay_defaults(params, family).items()
        if _section(key) not in inert and not dropped(key, value)
    }


def is_default(value: Any, default: Any) -> bool:
    """`value` is the table `default` in the same JSON form the fingerprint hashes
    (#1022): Python's `True == 1 == 1.0` would call a different value the default.
    Every comparison of a frozen value with its table default goes through this.
    Raises `ValueError` on a NaN or infinite value, as the fingerprint does."""
    return _canonical_json(value) == _canonical_json(default)


def _cost_key_allows(key: str, value: Any, default: Any) -> bool:
    """Whether a `costs.*` key at `value` is allowed when the family rules do not fix it:
    `per_side_bps`, `spread_bps` and `impact_coeff` may rise above their table default
    (a cost assumption may only get harsher); `adv_sessions` must equal its default."""
    if key in HIGHER_ALLOWED_COST_KEYS:
        return isinstance(value, int | float) and not isinstance(value, bool) and value >= default
    if key == "costs.adv_sessions":
        return is_default(value, default)
    return is_default(value, default)


def borrow_axis_allows(key: str, params: Mapping[str, Any]) -> bool:
    """A signed book may vary its borrow sensitivity list within a family (#2140)."""
    return key == "costs.borrow_sensitivity_bps" and params.get("portfolio.side") == "long_short"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(family: str, params: Mapping[str, Any], in_sample_start: date) -> str:
    """SHA-256 of the canonical JSON of the keys that decide what a run computes:
    `family`, every section it lists in full, `schedule.*`, `universe.*`,
    `execution.fill_price`, `costs.per_side_bps`, `in_sample_start` (record metadata,
    not a frozen param), `holdout.start` and `holdout.end`, through the canonical set."""
    canonical = canonical_frozen_set(params, family)
    sections = set(_FINGERPRINT_SECTIONS) | set(_own_sections(family))
    chosen = {
        key: value
        for key, value in canonical.items()
        if key in _FINGERPRINT_KEYS or _section(key) in sections
    }
    payload = {"family": family, "in_sample_start": in_sample_start.isoformat(), **chosen}
    return sha256(_canonical_json(payload).encode()).hexdigest()
