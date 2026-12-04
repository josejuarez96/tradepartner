"""Frozen-key defaults, `frozen_values`, the canonical set and the fingerprint
(strategy-lab spec "Pre-lab registrations and the defaults table", as far as
`backtest/frozen.py` reaches; T96)."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from tradepartner import config
from tradepartner.backtest import frozen, hypothesis
from tradepartner.config import Settings

SRC = Path(__file__).resolve().parents[2] / "src" / "tradepartner"
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "hypotheses" / "fixture-momentum.md"
PROF_FIXTURE = FIXTURE.with_name("fixture-profitability.md")
COMBINED_FIXTURE = FIXTURE.with_name("fixture-combined.md")
H1_FILE = SRC.parents[1] / "docs" / "hypotheses" / "h1-momentum-12-1.md"
SCHEDULE_KEYS = ("schedule.rebalance_cadence", "schedule.signal_anchor")
IN_SAMPLE_START = date(2019, 11, 29)
#: The table without T414's fifteen trailing `irrx.*` rows, so the negative-slice pins of
#: the entries before them keep reading the same rows.
#: Every entry before the `external` section's five (#3912 item 1) and the three #3961
#: `portfolio.*` rows after them, the last blocks.
_BEFORE_EXTERNAL = frozen.FROZEN_KEY_DEFAULTS[:-8]
_BEFORE_IRRX = _BEFORE_EXTERNAL[:-15]


@dataclass(frozen=True)
class _Record:
    params: dict[str, Any] = field(default_factory=dict)
    family: str = "momentum"


def _new_params(settings: Settings) -> dict[str, Any]:
    """A file registered after the lab: both `schedule` keys stored."""
    return hypothesis.frozen_params(hypothesis.parse_file(FIXTURE), settings)


def _pre_lab_params(settings: Settings) -> dict[str, Any]:
    """The same file as registered before the lab: no `schedule.*` keys."""
    return {k: v for k, v in _new_params(settings).items() if k not in SCHEDULE_KEYS}


def test_existing_table_entries_are_pinned_by_value() -> None:
    """Append-only and immutable: a later entry goes after these, never in place."""
    # `is_default` (JSON form), not `==`: a `True` edited to `1` must fail (#1022).
    assert frozen.is_default(
        frozen.FROZEN_KEY_DEFAULTS[:2],
        (
            ("schedule.rebalance_cadence", "month_end", 12),
            ("schedule.signal_anchor", "month_end", 12),
        ),
    )


def test_frozen_keys_outside_the_baseline_all_have_table_entries() -> None:
    keys = set(hypothesis.frozen_keys())
    table = {key for key, _default, _version in frozen.FROZEN_KEY_DEFAULTS}
    assert keys - frozen.LAB_BASELINE_FROZEN_KEYS <= table
    assert keys >= frozen.LAB_BASELINE_FROZEN_KEYS  # no frozen key removed or renamed
    assert table <= keys


RISK_FREE_SOURCE_KEY = "metrics.risk_free_source"


def test_table_defaults_are_the_config_defaults() -> None:
    dumped = Settings(_env_file=None).model_dump(mode="json")  # type: ignore[call-arg]
    for key, default, _version in frozen.FROZEN_KEY_DEFAULTS:
        section, _, name = key.partition(".")
        if key in (RISK_FREE_SOURCE_KEY, ISSUER_CLASS_KEYS[0]):
            continue  # the two exceptions (T170d, #2011; #3076): see the tests below
        assert frozen.is_default(dumped[section][name], default), key


def test_risk_free_source_is_the_one_default_the_table_does_not_follow() -> None:
    """T170d (#2011): the live default is `store`; the table entry stays `constant`, the
    value a registration stored before the key read, so no stored fingerprint moves."""
    dumped = Settings(_env_file=None).model_dump(mode="json")  # type: ignore[call-arg]
    assert dumped["metrics"]["risk_free_source"] == "store"
    table = {key: default for key, default, _version in frozen.FROZEN_KEY_DEFAULTS}
    assert table[RISK_FREE_SOURCE_KEY] == "constant"


def test_issuer_classes_live_default_excludes_while_the_table_keeps_the_old_rule() -> None:
    """#3076: the live default excludes BDCs, MLPs and foreign filers; the table entry is
    `[]`, the rule a registration stored before the key ran, so no stored fingerprint
    moves and a new registration leaving the key out freezes the exclusion."""
    dumped = Settings(_env_file=None).model_dump(mode="json")  # type: ignore[call-arg]
    assert dumped["universe"]["exclude_issuer_classes"] == ["bdc", "foreign", "mlp"]
    table = {key: default for key, default, _version in frozen.FROZEN_KEY_DEFAULTS}
    assert table[ISSUER_CLASS_KEYS[0]] == []


def test_frozen_module_is_a_leaf() -> None:
    tree = ast.parse((SRC / "backtest" / "frozen.py").read_text(encoding="utf-8"))
    imported = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    ours = {m for m in imported if m.startswith("tradepartner")}
    assert ours == {"tradepartner.config"}


def test_pre_lab_record_reads_month_end_and_keeps_its_hash(settings: Settings) -> None:
    from tradepartner.store import registry

    stored = _pre_lab_params(settings)
    before = registry.params_sha256(stored)
    values = frozen.frozen_values(_Record(stored))
    assert values["schedule.rebalance_cadence"] == "month_end"
    assert values["schedule.signal_anchor"] == "month_end"
    assert registry.params_sha256(stored) == before  # the stored set is not touched
    assert values == _new_params(settings)


def test_stored_values_win_over_the_defaults() -> None:
    values = frozen.frozen_values(_Record({"schedule.rebalance_cadence": "daily"}))
    assert values["schedule.rebalance_cadence"] == "daily"
    assert values["schedule.signal_anchor"] == "month_end"


def test_pre_lab_fingerprint_equals_the_file_with_defaults_written_out(
    settings: Settings,
) -> None:
    pre_lab, new = _pre_lab_params(settings), _new_params(settings)
    assert frozen.fingerprint("momentum", pre_lab, IN_SAMPLE_START) == frozen.fingerprint(
        "momentum", new, IN_SAMPLE_START
    )
    assert frozen.canonical_frozen_set(pre_lab, "momentum") == frozen.canonical_frozen_set(
        new, "momentum"
    )
    other_cadence = {**new, "schedule.rebalance_cadence": "week_end"}
    assert frozen.fingerprint("momentum", other_cadence, IN_SAMPLE_START) != frozen.fingerprint(
        "momentum", new, IN_SAMPLE_START
    )


def test_a_key_added_with_a_table_entry_changes_no_fingerprint_or_canonical_set(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = [_pre_lab_params(settings), _new_params(settings)]
    prints = [frozen.fingerprint("momentum", p, IN_SAMPLE_START) for p in stored]
    sets = [frozen.canonical_frozen_set(p, "momentum") for p in stored]
    monkeypatch.setattr(
        frozen,
        "FROZEN_KEY_DEFAULTS",
        (*frozen.FROZEN_KEY_DEFAULTS, ("universe.new_rule", False, 99)),
    )
    assert [frozen.fingerprint("momentum", p, IN_SAMPLE_START) for p in stored] == prints
    assert [frozen.canonical_frozen_set(p, "momentum") for p in stored] == sets
    # A file registered afterwards stores the key at its default: same fingerprint.
    with_key = {**stored[1], "universe.new_rule": False}
    assert frozen.fingerprint("momentum", with_key, IN_SAMPLE_START) == prints[1]


def test_family_and_its_signal_section_are_in_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    params = {
        "strategy.formation_months": 12,
        "strategy.skip_months": 1,
        "strategy.extra": 1,
        "schedule.rebalance_cadence": "month_end",
        "universe.min_price": 5.0,
    }
    a = frozen.fingerprint("momentum", params, IN_SAMPLE_START)
    b = frozen.fingerprint("oracle", params, IN_SAMPLE_START)
    assert a != b
    # A table key inside the family's signal section stays even at its default; a
    # `schedule.*` key at its default leaves.
    monkeypatch.setattr(
        frozen,
        "FROZEN_KEY_DEFAULTS",
        (*frozen.FROZEN_KEY_DEFAULTS, ("strategy.extra", 1, 99)),
    )
    momentum = frozen.canonical_frozen_set(params, "momentum")
    assert momentum["strategy.extra"] == 1
    assert "schedule.rebalance_cadence" not in momentum
    # Since T128 (ADR 0014 point 2), `oracle` resolves through its registry entry
    # whose `sections=("strategy",)`, so default-valued `strategy.*` keys are kept
    # as for `momentum`. The hash still differs by `family` in the payload (above).
    assert frozen.canonical_frozen_set(params, "oracle")["strategy.extra"] == 1


@pytest.mark.parametrize(
    ("default", "stored", "kept"),
    [
        (1, 1, False),
        (1, True, True),
        (1, 1.0, True),
        (True, 1, True),
        (True, True, False),
        (1.0, 1, True),
        ([1, 2], [1, 2], False),
        ([1, 2], [1.0, 2], True),
        ([1, 2], [True, 2], True),
        ([1, 2], (1, 2), False),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}, False),
    ],
)
def test_canonical_set_compares_a_default_by_type_as_well(
    monkeypatch: pytest.MonkeyPatch, default: Any, stored: Any, kept: bool
) -> None:
    """#1022: `True == 1 == 1.0` in Python, but they are different frozen values; a
    stored value is left out only when it is the default in the same JSON form."""
    monkeypatch.setattr(
        frozen,
        "FROZEN_KEY_DEFAULTS",
        (*frozen.FROZEN_KEY_DEFAULTS, ("schedule.extra", default, 99)),
    )
    canonical = frozen.canonical_frozen_set({"schedule.extra": stored}, "momentum")
    assert ("schedule.extra" in canonical) is kept
    # The fingerprint tells a kept value from the default, and ignores a dropped one.
    as_default = frozen.fingerprint("momentum", {"schedule.extra": default}, IN_SAMPLE_START)
    as_stored = frozen.fingerprint("momentum", {"schedule.extra": stored}, IN_SAMPLE_START)
    assert (as_stored != as_default) is kept


def test_is_default_refuses_nan() -> None:
    with pytest.raises(ValueError):
        frozen.is_default(float("nan"), float("nan"))


# --- The family registry: unlisted-family failures (ADR 0014, T128) ----------


def test_inert_sections_raises_for_an_unlisted_family() -> None:
    """The momentum fallback goes (ADR 0014 point 2)."""
    with pytest.raises(KeyError):
        frozen.inert_sections("nosuch")


def test_fingerprint_raises_for_an_unlisted_family() -> None:
    with pytest.raises(KeyError):
        frozen.fingerprint("nosuch", {}, IN_SAMPLE_START)


def test_three_section_family_hashes_all_and_has_no_inert_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test-only spec that lists three sections freezes and hashes all three and has no
    inert section (ADR 0014 point 2: `combined` is the real caller, T130)."""
    from tradepartner import config as config_module

    original = config_module.FAMILIES["momentum"]
    composed = type(original)(
        sections=("strategy", "profitability", "combined"),
        params_model=original.params_model,
        parent=None,
        engine_ready=True,
        paper_ready=False,
        exclusion_reasons=original.exclusion_reasons,
        count_names=original.count_names,
        benchmark=None,
        sweepable_keys=(),
    )
    monkeypatch.setitem(config_module.FAMILIES, "momentum", composed)
    assert frozen.inert_sections("momentum") == {"irrx", "external"}  # the later families' sections
    params = {
        "strategy.top_fraction": 0.3,
        "profitability.top_fraction": 0.4,
        "combined.top_fraction": 0.5,
    }
    base = frozen.fingerprint("momentum", params, IN_SAMPLE_START)
    for key in ("strategy.top_fraction", "profitability.top_fraction", "combined.top_fraction"):
        moved = {**params, key: params[key] + 0.1}
        assert frozen.fingerprint("momentum", moved, IN_SAMPLE_START) != base


def test_fingerprint_reads_only_the_keys_that_decide_a_run(settings: Settings) -> None:
    params = _new_params(settings)
    base = frozen.fingerprint("momentum", params, IN_SAMPLE_START)
    for key, value in (
        ("metrics.risk_free_rate", 0.05),
        ("costs.sensitivity_per_side_bps", [1.0]),
        ("backtest.initial_capital", 1.0),
    ):
        assert frozen.fingerprint("momentum", {**params, key: value}, IN_SAMPLE_START) == base
    for key, value in (
        ("costs.per_side_bps", 99.0),
        ("execution.fill_price", "open" if params["execution.fill_price"] != "open" else "close"),
        ("holdout.start", "2024-02-01"),
        ("universe.min_price", 99.0),
        ("strategy.top_fraction", 0.5),
    ):
        assert frozen.fingerprint("momentum", {**params, key: value}, IN_SAMPLE_START) != base
    assert frozen.fingerprint("momentum", params, date(2017, 1, 31)) != base


def test_profitability_fingerprint_hashes_its_own_section_only(settings: Settings) -> None:
    params = hypothesis.frozen_params(hypothesis.parse_file(PROF_FIXTURE), settings)
    base = frozen.fingerprint("profitability", params, IN_SAMPLE_START)
    assert (
        frozen.fingerprint(
            "profitability", {**params, "strategy.top_fraction": 0.9}, IN_SAMPLE_START
        )
        == base
    )
    assert (
        frozen.fingerprint(
            "profitability", {**params, "profitability.top_fraction": 0.9}, IN_SAMPLE_START
        )
        != base
    )


def test_oracle_fingerprint_keeps_its_momentum_signal_section(settings: Settings) -> None:
    params = _new_params(settings)
    base = frozen.fingerprint("oracle", params, IN_SAMPLE_START)
    assert (
        frozen.fingerprint("oracle", {**params, "strategy.top_fraction": 0.9}, IN_SAMPLE_START)
        != base
    )


# --- the `profitability` family (backtest spec amendment #720, T85) -----------

#: Computed on main at cace512, before T85, over `Settings(_env_file=None)`.
TWIN_FINGERPRINT = "bdbb8d9f81d744f24e8d2fc9c8598bbe4436e19c17e036636f19895f340fb496"
TWIN_PARAMS_SHA256 = "77b0e33b533eb09ea964c04fdcb85dbce425d1b31d8fa99fdae53e383696e7d6"
TWIN_PRE_LAB_PARAMS_SHA256 = "22fedb1cf5f53d68ecf69f9e6d5ec912cb573aee07ba2932728dcab3c178403d"
H1_PRE_LAB_PARAMS_SHA256 = "09f34af0bb58adab0883ea6172683cf3dc11c457adfe4a5595868b36d5eeeb46"
H1_FINGERPRINT = "534917a58a4f8c5dfe17330b3e2d06faf38111de553fd467886a06c147f609a4"

PROFITABILITY_DEFAULTS = (
    ("profitability.basis", "gross", 12),
    ("profitability.annual_period_days", [350, 380], 12),
    ("profitability.max_fact_age_days", 548, 12),
    ("profitability.exclude_sic_ranges", [[6000, 6999]], 12),
    ("profitability.include_derived", True, 12),
    ("profitability.top_fraction", 0.10, 12),
    ("profitability.weighting", "equal", 12),
)

#: The `combined` fixture twin's frozen values (T130), computed on this branch over
#: `Settings(_env_file=None)`. `COMBINED_LATER_KEYS` landed after: the params hash is
#: over the set without them (a `combined` registration stored before #1358).
COMBINED_FINGERPRINT = "810686f134111c9bddfc9194050de71ed65a497ba0acf7c4fd43052e26a3b9d2"
COMBINED_PARAMS_SHA256 = "239dd0b6cfbc1fc1ef21e48831dfdae80b6d67a3688ab3d172a9bcb290163094"
COMBINED_DEFAULTS = (
    ("combined.top_fraction", 0.10, 16),
    ("combined.weighting", "equal", 16),
)
#: T170b's three keys: stored by a registration made after it, absent from the pinned sets.
RISK_FREE_KEYS = (
    "metrics.risk_free_source",
    "metrics.risk_free_series",
    "metrics.risk_free_basis",
)
#: T209a's three post-registration own-section keys (backtest spec amendment #1731).
HOLD_KEYS = ("strategy.hold_sessions", "strategy.hold_target_names", "strategy.rebalance_band")
#: T210's three post-registration `costs.*` keys (backtest spec amendment #1792).
COST_KEYS = (
    "costs.spread_bps",
    "costs.impact_coeff",
    "costs.adv_sessions",
    "costs.borrow_bps_per_year",
    "costs.borrow_sensitivity_bps",
)
#: T217's three post-registration own-section keys (backtest spec amendment #1820).
SHOCK_KEYS = ("strategy.signal_delay_sessions", "strategy.placebo", "strategy.placebo_seed")
#: T219's five post-registration `portfolio.*` keys (backtest spec amendment #1872).
PORTFOLIO_KEYS = (
    "portfolio.side",
    "portfolio.gross_exposure",
    "portfolio.net_exposure",
    "portfolio.short_min_price",
    "portfolio.short_cover_weight",
    "portfolio.max_weight",
    "portfolio.sizing",
    "portfolio.vol_lookback_sessions",
)
#: T328a's delisting failure-return policy key (#2670), a table entry at version 45.
DELISTING_POLICY_KEYS = ("backtest.delisting_failure_return",)
#: #3055's split-dating switch, a table entry at version 46.
SPLIT_DATING_KEYS = ("universe.shares_split_dating",)
#: #3076's issuer-class exclusion, a table entry at version 48.
ISSUER_CLASS_KEYS = ("universe.exclude_issuer_classes",)
#: T187's successor-chain keys (#821), table entries at version 31.
CHAIN_KEYS = (
    "master.chains",
    "master.chains_dismissed",
    "master.chain_window_sessions",
    "master.chain_max_price_ratio",
)
COMBINED_LATER_KEYS = (
    "strategy.turnover_top_fraction",
    *RISK_FREE_KEYS,
    *HOLD_KEYS,
    "universe.rank_by",
    *COST_KEYS,
    *SHOCK_KEYS,
    *CHAIN_KEYS,
    "adjust.apply_spin_offs",
    "strategy.hold_top_fraction",
    *PORTFOLIO_KEYS,
    *DELISTING_POLICY_KEYS,
    *SPLIT_DATING_KEYS,
    *ISSUER_CLASS_KEYS,
)


def _before(params: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: v for k, v in params.items() if k not in keys}


#: The pins describe the records on the owner's store, which store the old universe
#: (ADR 0006 amendment 2026-10-11, #1540, property 6); the live default is now `[]`.
#: Likewise #3076's issuer classes: those records predate the key, which they read at
#: its table default `[]` while the live default excludes BDCs, MLPs and foreign filers.
#: And #3384's exchange list: the records store the three venues, the live default adds TXSE.
_PINNED_UNIVERSE = {
    "exclude_sic_ranges": [[4900, 4999]],
    "exclude_issuer_classes": [],
    "exchanges": ["NYSE", "NASDAQ", "NYSE_AMERICAN"],
}


def _defaults_settings() -> Settings:
    return Settings(_env_file=None, universe=_PINNED_UNIVERSE)


def _prof_params(settings: Settings) -> dict[str, Any]:
    return hypothesis.frozen_params(hypothesis.parse_file(PROF_FIXTURE), settings)


def test_profitability_table_entries_are_pinned_by_value() -> None:
    assert frozen.is_default(frozen.FROZEN_KEY_DEFAULTS[2:9], PROFITABILITY_DEFAULTS)
    assert frozen.FAMILY_SIGNAL_SECTIONS["profitability"] == "profitability"


def test_stale_listing_entry_is_pinned_by_value() -> None:
    """#1199: the key enters at its real default (strategy-lab spec, Frozen-key defaults)."""
    assert frozen.is_default(
        frozen.FROZEN_KEY_DEFAULTS[9:10], (("gap.stale_listing_sessions", 63, 16),)
    )


#: Frozen keys that landed after the twin hashes were pinned: a registration made
#: before them stores none, so the pinned hashes are over the set without them.
LATER_KEYS = (
    "gap.stale_listing_sessions",
    "strategy.turnover_top_fraction",
    *RISK_FREE_KEYS,
    *HOLD_KEYS,
    "universe.rank_by",
    *COST_KEYS,
    *SHOCK_KEYS,
    *CHAIN_KEYS,
    "adjust.apply_spin_offs",
    "strategy.hold_top_fraction",
    *PORTFOLIO_KEYS,
    *DELISTING_POLICY_KEYS,
    *SPLIT_DATING_KEYS,
    *ISSUER_CLASS_KEYS,
)


def test_h1_twin_canonical_set_fingerprint_and_hash_unchanged() -> None:
    from tradepartner.store import registry

    settings = _defaults_settings()
    current = _new_params(settings)
    new = {k: v for k, v in current.items() if k not in LATER_KEYS}
    pre_lab = {k: v for k, v in _pre_lab_params(settings).items() if k not in LATER_KEYS}
    assert not any(k.startswith("profitability.") for k in new)
    assert registry.params_sha256(new) == TWIN_PARAMS_SHA256
    assert registry.params_sha256(pre_lab) == TWIN_PRE_LAB_PARAMS_SHA256
    for params in (current, new, pre_lab):
        assert frozen.fingerprint("momentum", params, date(2017, 1, 31)) == TWIN_FINGERPRINT
        canonical = frozen.canonical_frozen_set(params, "momentum")
        assert not any(k.startswith("profitability.") for k in canonical)
    # The real H1 file over default settings: its pre-lab stored set and fingerprint.
    parsed = hypothesis.parse_file(H1_FILE)
    h1 = hypothesis.frozen_params(parsed, settings)
    h1_pre_lab = {k: v for k, v in h1.items() if k not in (*SCHEDULE_KEYS, *LATER_KEYS)}
    assert registry.params_sha256(h1_pre_lab) == H1_PRE_LAB_PARAMS_SHA256
    assert frozen.fingerprint("momentum", h1, parsed.in_sample_start) == H1_FINGERPRINT


def test_h1_file_under_live_defaults_stores_no_exclusion_and_fingerprints_differently() -> None:
    """Property 2/6 of the ADR 0006 amendment (#1540): computed, not registered."""
    parsed = hypothesis.parse_file(H1_FILE)
    live = hypothesis.frozen_params(parsed, Settings(_env_file=None))  # type: ignore[call-arg]
    assert live["universe.exclude_sic_ranges"] == []
    assert frozen.fingerprint("momentum", live, parsed.in_sample_start) != H1_FINGERPRINT


def test_momentum_record_overlays_no_profitability_default(settings: Settings) -> None:
    values = frozen.frozen_values(_Record(_pre_lab_params(settings)))
    assert not any(k.startswith("profitability.") for k in values)
    prof = frozen.frozen_values(_Record({}, family="profitability"))
    assert prof["profitability.max_fact_age_days"] == 548


def test_profitability_fingerprint_differs_from_the_twin_by_family(settings: Settings) -> None:
    momentum, prof = _new_params(settings), _prof_params(settings)
    shared = set(momentum) & set(prof)
    assert shared == {k for k in momentum if not k.startswith("strategy.")}
    assert all(momentum[k] == prof[k] for k in shared)
    assert frozen.fingerprint("profitability", prof, IN_SAMPLE_START) != frozen.fingerprint(
        "momentum", momentum, IN_SAMPLE_START
    )
    canonical = frozen.canonical_frozen_set(prof, "profitability")
    assert {k for k in canonical if k.startswith("profitability.")} == {
        key for key, _default, _version in PROFITABILITY_DEFAULTS
    }  # its own section kept in full, default-valued keys included
    assert not any(k.startswith("strategy.") for k in canonical)


def test_profitability_hash_and_fingerprint_ignore_live_strategy(settings: Settings) -> None:
    from tradepartner.store import registry

    base = _prof_params(settings)
    live = settings.model_copy(
        update={"strategy": settings.strategy.model_copy(update={"top_fraction": 0.5})}
    )
    moved = _prof_params(live)
    assert registry.params_sha256(moved) == registry.params_sha256(base)
    assert frozen.fingerprint("profitability", moved, IN_SAMPLE_START) == frozen.fingerprint(
        "profitability", base, IN_SAMPLE_START
    )
    # A stray `strategy.*` key in a profitability set is never fingerprinted.
    stray = {**base, "strategy.top_fraction": 0.5}
    assert frozen.fingerprint("profitability", stray, IN_SAMPLE_START) == frozen.fingerprint(
        "profitability", base, IN_SAMPLE_START
    )


# --- the `combined` family (hypothesis backlog B4; ADR 0014 point 6, T130) ------


def _combined_params(settings: Settings) -> dict[str, Any]:
    return hypothesis.frozen_params(hypothesis.parse_file(COMBINED_FIXTURE), settings)


def _combined_defaults_settings() -> Settings:
    return Settings(_env_file=None, universe=_PINNED_UNIVERSE)


def test_combined_table_entries_are_pinned_by_value() -> None:
    """Append-only: the `combined.*` defaults land after the stale-listing entry."""
    assert frozen.is_default(frozen.FROZEN_KEY_DEFAULTS[10:12], COMBINED_DEFAULTS)
    assert frozen.FAMILY_SIGNAL_SECTIONS["combined"] == "combined"


def test_combined_twin_frozen_set_and_fingerprint_pinned() -> None:
    from tradepartner.store import registry

    settings = _combined_defaults_settings()
    params = _combined_params(settings)
    assert registry.params_sha256(_before(params, COMBINED_LATER_KEYS)) == COMBINED_PARAMS_SHA256
    for stored in (params, _before(params, COMBINED_LATER_KEYS)):
        assert frozen.fingerprint("combined", stored, date(2017, 1, 31)) == COMBINED_FINGERPRINT
    canonical = frozen.canonical_frozen_set(params, "combined")
    # Its listed sections are kept whole: both sub-signals' keys, default-valued ones too.
    assert {k for k in canonical if k.startswith("combined.")} == {
        key for key, _default, _version in COMBINED_DEFAULTS
    }
    assert any(k.startswith("strategy.") for k in canonical)
    assert any(k.startswith("profitability.") for k in canonical)


def test_combined_twin_ignores_live_sub_signal_keys() -> None:
    """The fixture names both sub-signals' keys, so a live `strategy.*` or
    `profitability.*` change moves neither the stored frozen set nor its hash (T130)."""
    from tradepartner.store import registry

    settings = _combined_defaults_settings()
    base = _combined_params(settings)
    live = settings.model_copy(
        update={
            "strategy": settings.strategy.model_copy(
                update={"formation_months": 6, "skip_months": 0, "top_fraction": 0.5}
            ),
            "profitability": settings.profitability.model_copy(
                update={"top_fraction": 0.9, "max_fact_age_days": 100}
            ),
        }
    )
    moved = _combined_params(live)
    assert moved == base
    assert registry.params_sha256(_before(moved, COMBINED_LATER_KEYS)) == COMBINED_PARAMS_SHA256
    assert frozen.fingerprint("combined", moved, date(2017, 1, 31)) == COMBINED_FINGERPRINT
    assert frozen.canonical_frozen_set(moved, "combined") == frozen.canonical_frozen_set(
        base, "combined"
    )


def test_momentum_and_combined_fingerprints_still_ignore_each_other_s_sections(
    settings: Settings,
) -> None:
    """A `strategy.*` key in a profitability set is ignored, and `combined`'s sections are
    frozen in full, so the pinned momentum twin is untouched by T130."""
    momentum = _new_params(settings)
    assert frozen.fingerprint("momentum", momentum, IN_SAMPLE_START) == frozen.fingerprint(
        "momentum", {**momentum, "combined.top_fraction": 0.9}, IN_SAMPLE_START
    )
    assert not any(
        k.startswith("combined.") for k in frozen.canonical_frozen_set(momentum, "momentum")
    )


# Today's readers of a `HypothesisRecord`'s `.params` outside `frozen.frozen_values` and
# `load_frozen`. T97, T98, T100 and T111 each remove their files from this list.
PARAMS_READERS_ALLOWLIST: set[str] = set()
#: `.params` attributes that are not a `HypothesisRecord` (a plan-read bundle's `Settings`;
#: the explore command's own question and condition objects, which register nothing).
NOT_A_RECORD = {
    "execution/planning.py",
    "explore/conditions.py",
    "explore/engine.py",
    "explore/frame.py",  # the frame manifest prints the question's `.params()`
    "explore/log.py",
    "explore/spec.py",
    "discovery/screens.py",  # its `.params` are a screen spec's, not a record's
}


def test_no_module_reads_record_params_outside_the_accessor() -> None:
    readers: set[str] = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if any(isinstance(n, ast.Attribute) and n.attr == "params" for n in ast.walk(tree)):
            readers.add(path.relative_to(SRC).as_posix())
    allowed = {"backtest/frozen.py", "backtest/hypothesis.py"}
    assert readers - allowed - NOT_A_RECORD <= PARAMS_READERS_ALLOWLIST
    assert "store/registry.py" not in readers


# --- literal pins taken on `main`'s code before the turnover key (#1358, T165) -------

#: B3 (the profitability fixture twin and the real B3 file) and `oracle` (the momentum
#: fixture twin read as `oracle`), computed on `main` at 3de454d7 over
#: `Settings(_env_file=None)`, before `strategy.turnover_top_fraction` existed. Canonical
#: sets are pinned by `registry.params_sha256` of the set.
B3_TWIN_FINGERPRINT = "0d4670860b79d1591c1d00ad34ba98c34ba5451745d3257ec3b42c5a1d9caf1c"
B3_TWIN_CANONICAL_SHA256 = "6059282b4af951d4ac6088150a8eacc3c7e6877410660bcc1f3e169843869642"
B3_TWIN_PARAMS_SHA256 = "7e72f97a0594055f002d33de2dde181a1fda8341e2a67117a57f50b7bed643f0"
B3_FILE_FINGERPRINT = "0ef4ebf725560b73ccc8157e4d477f07facc16116bea44016bbef4f06ec9ae83"
B3_FILE_CANONICAL_SHA256 = "ada9a26f7a0172abbc27419bf6adca29443be3d64032847c024951df0f398a2c"
B3_FILE_PARAMS_SHA256 = "c1b7e7002cf6160828210c3fbc72483113622740b9c21b526762d8d63d72f1d4"
ORACLE_TWIN_FINGERPRINT = "2fc196fad5d1fbe618d51a1adc7d8e02f664fae55b32d3cbfef90d011ca17ae5"
ORACLE_TWIN_CANONICAL_SHA256 = "22fedb1cf5f53d68ecf69f9e6d5ec912cb573aee07ba2932728dcab3c178403d"
B3_FILE = H1_FILE.with_name("b3-gross-profitability.md")


@pytest.mark.parametrize(
    ("path", "fingerprint", "canonical_sha256", "params_sha256"),
    [
        (PROF_FIXTURE, B3_TWIN_FINGERPRINT, B3_TWIN_CANONICAL_SHA256, B3_TWIN_PARAMS_SHA256),
        (B3_FILE, B3_FILE_FINGERPRINT, B3_FILE_CANONICAL_SHA256, B3_FILE_PARAMS_SHA256),
    ],
)
def test_b3_fingerprint_canonical_set_and_hash_are_pinned(
    path: Path, fingerprint: str, canonical_sha256: str, params_sha256: str
) -> None:
    from tradepartner.store import registry

    parsed = hypothesis.parse_file(path)
    params = hypothesis.frozen_params(parsed, _defaults_settings())
    assert (
        registry.params_sha256(
            _before(
                params,
                (
                    *RISK_FREE_KEYS,
                    "universe.rank_by",
                    *COST_KEYS,
                    *CHAIN_KEYS,
                    "adjust.apply_spin_offs",
                    "strategy.hold_top_fraction",
                    *PORTFOLIO_KEYS,
                    *DELISTING_POLICY_KEYS,
                    *SPLIT_DATING_KEYS,
                    *ISSUER_CLASS_KEYS,
                ),
            )
        )
        == params_sha256
    )
    assert frozen.fingerprint(parsed.family, params, parsed.in_sample_start) == fingerprint
    canonical = frozen.canonical_frozen_set(params, parsed.family)
    assert registry.params_sha256(canonical) == canonical_sha256
    # B3's seven keys stay in its canonical set (decision 13 holds for them).
    assert {key for key, _default, _version in PROFITABILITY_DEFAULTS} <= set(canonical)


def test_oracle_fingerprint_and_canonical_set_are_pinned() -> None:
    from tradepartner.store import registry

    parsed = hypothesis.parse_file(FIXTURE)
    params = hypothesis.frozen_params(parsed, _defaults_settings())
    assert frozen.fingerprint("oracle", params, parsed.in_sample_start) == ORACLE_TWIN_FINGERPRINT
    canonical = frozen.canonical_frozen_set(params, "oracle")
    assert registry.params_sha256(canonical) == ORACLE_TWIN_CANONICAL_SHA256


# --- the turnover key and decision 13's carve-out (#1358, T165) ----------------------

TURNOVER_KEY = "strategy.turnover_top_fraction"
BUFFER_KEY = "strategy.hold_top_fraction"


def test_turnover_entry_is_last_and_pinned_by_value() -> None:
    assert frozen.is_default(frozen.FROZEN_KEY_DEFAULTS[12:13], ((TURNOVER_KEY, 1.0, 19),))


def test_post_registration_own_keys_pinned_and_each_a_listed_table_key() -> None:
    """Append-only (removing a member moves every stored own-section fingerprint)."""
    assert (
        frozenset({TURNOVER_KEY, *HOLD_KEYS, *SHOCK_KEYS, BUFFER_KEY})
        == frozen.POST_REGISTRATION_OWN_KEYS
    )
    table = {key for key, _default, _version in frozen.FROZEN_KEY_DEFAULTS}
    listed = {section for spec in config.FAMILIES.values() for section in spec.sections}
    for key in frozen.POST_REGISTRATION_OWN_KEYS:
        assert key in table
        assert key.partition(".")[0] in listed


def test_a_post_registration_key_at_its_default_is_left_out_of_every_own_section() -> None:
    settings = _defaults_settings()
    for family, params in (
        ("momentum", _new_params(settings)),
        ("oracle", _new_params(settings)),
        ("combined", _combined_params(settings)),
    ):
        assert params[TURNOVER_KEY] == 1.0  # stored at its default
        assert TURNOVER_KEY not in frozen.canonical_frozen_set(params, family)
        # A key the family registered with stays in at its default (decision 13).
        assert "strategy.top_fraction" in frozen.canonical_frozen_set(
            {**params, "strategy.top_fraction": 0.10}, family
        )


def _twin_with(tmp_path: Path, line: str | None) -> Path:
    text = FIXTURE.read_text()
    if line is not None:
        text = text.replace(
            "signal_total_return = true\n", f"signal_total_return = true\n{line}\n", 1
        )
    path = tmp_path / FIXTURE.name
    path.write_text(text)
    return path


def test_a_momentum_file_naming_the_default_is_the_twin_and_another_value_is_not(
    tmp_path: Path,
) -> None:
    from tradepartner.store import registry

    settings = _defaults_settings()
    twin = _new_params(settings)
    twin_canonical = frozen.canonical_frozen_set(twin, "momentum")
    explicit = hypothesis.frozen_params(
        hypothesis.parse_file(_twin_with(tmp_path, "turnover_top_fraction = 1.0")), settings
    )
    assert explicit == twin
    assert frozen.fingerprint("momentum", explicit, date(2017, 1, 31)) == TWIN_FINGERPRINT
    assert frozen.canonical_frozen_set(explicit, "momentum") == twin_canonical
    assert registry.params_sha256(twin_canonical) == TWIN_PRE_LAB_PARAMS_SHA256
    screened = hypothesis.frozen_params(
        hypothesis.parse_file(_twin_with(tmp_path, "turnover_top_fraction = 0.20")), settings
    )
    assert screened[TURNOVER_KEY] == 0.2
    assert frozen.fingerprint("momentum", screened, date(2017, 1, 31)) != TWIN_FINGERPRINT
    canonical = frozen.canonical_frozen_set(screened, "momentum")
    assert canonical[TURNOVER_KEY] == 0.2
    assert {k: v for k, v in canonical.items() if k != TURNOVER_KEY} == twin_canonical


# --- the risk-free keys (backtest spec amendment #1498, T170b) ------------------------


def test_risk_free_entries_are_pinned_by_value() -> None:
    assert frozen.is_default(
        frozen.FROZEN_KEY_DEFAULTS[13:16],
        (
            ("metrics.risk_free_source", "constant", 28),
            ("metrics.risk_free_series", "DTB3", 28),
            ("metrics.risk_free_basis", "discount", 28),
        ),
    )


def test_hold_entries_are_pinned_by_value() -> None:
    """T209a: hold mode's keys land after T170b's, in id order, at their defaults."""
    assert frozen.is_default(
        frozen.FROZEN_KEY_DEFAULTS[16:19],
        (
            ("strategy.hold_sessions", 1, 28),
            ("strategy.hold_target_names", 0, 28),
            ("strategy.rebalance_band", 0.0, 28),
        ),
    )


def test_hold_keys_are_post_registration_and_leave_every_fingerprint() -> None:
    """H1's and the TWIN's canonical set, fingerprint and hash do not move: the three
    keys at their defaults are left out even of `strategy`'s own canonical set."""
    settings = _defaults_settings()
    current = _new_params(settings)
    assert all(k in current for k in HOLD_KEYS)
    without = {k: v for k, v in current.items() if k not in HOLD_KEYS}
    for family_params in (current, without):
        assert frozen.fingerprint("momentum", family_params, date(2017, 1, 31)) == TWIN_FINGERPRINT
    canonical = frozen.canonical_frozen_set(current, "momentum")
    assert canonical == frozen.canonical_frozen_set(without, "momentum")
    assert not set(HOLD_KEYS) & set(canonical)
    assert set(HOLD_KEYS) <= frozen.POST_REGISTRATION_OWN_KEYS


def test_risk_free_keys_are_frozen_and_none_enters_the_fingerprint() -> None:
    keys = set(hypothesis.frozen_keys())
    assert set(RISK_FREE_KEYS) <= keys
    assert not set(RISK_FREE_KEYS) & set(frozen._FINGERPRINT_KEYS)
    assert "metrics" not in frozen._FINGERPRINT_SECTIONS


def test_risk_free_keys_leave_every_canonical_set_and_fingerprint_where_they_were() -> None:
    """H1's and the TWIN's canonical set, fingerprint and hash do not move: the three keys
    are left out of the canonical set whatever their value (owner decision (a), #2011,
    T170d), so a `store` trial, the live default since T170d, shares the pair."""
    settings = _defaults_settings()
    current = _new_params(settings)
    assert all(k in current for k in RISK_FREE_KEYS)
    without = {k: v for k, v in current.items() if k not in RISK_FREE_KEYS}
    for family_params in (current, without):
        assert frozen.fingerprint("momentum", family_params, date(2017, 1, 31)) == TWIN_FINGERPRINT
    canonical = frozen.canonical_frozen_set(current, "momentum")
    assert canonical == frozen.canonical_frozen_set(without, "momentum")
    assert not set(RISK_FREE_KEYS) & set(canonical)
    for other in (
        {"metrics.risk_free_source": "constant"},
        {"metrics.risk_free_source": "store"},
        {"metrics.risk_free_series": "DGS3MO", "metrics.risk_free_basis": "yield"},
    ):
        varied = {**current, **other}
        assert frozen.fingerprint("momentum", varied, date(2017, 1, 31)) == TWIN_FINGERPRINT
        assert frozen.canonical_frozen_set(varied, "momentum") == canonical
    assert frozenset(RISK_FREE_KEYS) == frozen.CANONICAL_EXCLUDED_KEYS


# --- `universe.rank_by` (ADR 0023 D4, T212) ------------------------------------------

RANK_BY_KEY = "universe.rank_by"


def test_rank_by_entry_is_pinned_by_value() -> None:
    assert frozen.is_default(frozen.FROZEN_KEY_DEFAULTS[19:20], ((RANK_BY_KEY, "cap", 28),))
    assert RANK_BY_KEY not in frozen.POST_REGISTRATION_OWN_KEYS  # universe is no family's own


def test_rank_by_at_cap_moves_no_fingerprint_and_no_canonical_set() -> None:
    """The default entry is left out of the canonical set and the fingerprint, so a
    registration stored without the key (every registered family) reads the same as one
    that freezes `cap`; `dollar_volume` is a different universe and fingerprints so."""
    settings = _defaults_settings()
    for family, params in (
        ("momentum", _new_params(settings)),
        ("combined", _combined_params(settings)),
    ):
        start = date(2017, 1, 31)
        without = _before(params, (RANK_BY_KEY,))
        assert params[RANK_BY_KEY] == "cap"
        assert frozen.fingerprint(family, params, start) == frozen.fingerprint(
            family, without, start
        )
        assert frozen.canonical_frozen_set(params, family) == frozen.canonical_frozen_set(
            without, family
        )
        assert RANK_BY_KEY not in frozen.canonical_frozen_set(params, family)
        forward = {**params, RANK_BY_KEY: "dollar_volume"}
        assert frozen.fingerprint(family, forward, start) != frozen.fingerprint(
            family, params, start
        )
        assert frozen.canonical_frozen_set(forward, family)[RANK_BY_KEY] == "dollar_volume"


# --- the kill ladder's delay and placebo keys (backtest spec amendment #1820, T217) ----

SHOCK_ENTRIES = (
    ("strategy.signal_delay_sessions", 0, 29),
    ("strategy.placebo", "none", 29),
    ("strategy.placebo_seed", 0, 29),
)


def test_shock_entries_are_last_and_pinned_by_value() -> None:
    """Appended in landing order (#1792) at their defaults, at schema version 29; the
    last-entry pin is these three's until a later entry lands and re-pins it."""
    assert frozen.is_default(frozen.FROZEN_KEY_DEFAULTS[20:23], SHOCK_ENTRIES)
    keys = [key for key, _default, _version in frozen.FROZEN_KEY_DEFAULTS]
    assert keys.index(SHOCK_KEYS[0]) > keys.index(RANK_BY_KEY)
    assert set(SHOCK_KEYS) <= set(hypothesis.frozen_keys())


def test_shock_keys_are_post_registration_and_leave_every_fingerprint() -> None:
    """H1's and the TWIN's canonical set and fingerprint do not move: the three keys at
    their defaults are stored by a new registration and left out of `strategy`'s own
    canonical set, for every family that lists `strategy`."""
    settings = _defaults_settings()
    assert set(SHOCK_KEYS) <= frozen.POST_REGISTRATION_OWN_KEYS
    current = _new_params(settings)
    assert (
        current["strategy.signal_delay_sessions"],
        current["strategy.placebo"],
        current["strategy.placebo_seed"],
    ) == (0, "none", 0)
    without = _before(current, SHOCK_KEYS)
    for family_params in (current, without):
        assert frozen.fingerprint("momentum", family_params, date(2017, 1, 31)) == TWIN_FINGERPRINT
    for family, params in (
        ("momentum", current),
        ("oracle", current),
        ("combined", _combined_params(settings)),
    ):
        canonical = frozen.canonical_frozen_set(params, family)
        assert not set(SHOCK_KEYS) & set(canonical)
        assert canonical == frozen.canonical_frozen_set(_before(params, SHOCK_KEYS), family)
    # A registration stored before the keys reads them at their table defaults.
    values = frozen.frozen_values(_Record(without))
    assert {k: values[k] for k in SHOCK_KEYS} == {
        "strategy.signal_delay_sessions": 0,
        "strategy.placebo": "none",
        "strategy.placebo_seed": 0,
    }
    # The real H1 file still fingerprints as registered.
    parsed = hypothesis.parse_file(H1_FILE)
    h1 = hypothesis.frozen_params(parsed, settings)
    assert frozen.fingerprint("momentum", h1, parsed.in_sample_start) == H1_FINGERPRINT


def test_a_momentum_file_naming_the_shock_defaults_is_the_twin(tmp_path: Path) -> None:
    from tradepartner.store import registry

    settings = _defaults_settings()
    twin = _new_params(settings)
    explicit = hypothesis.frozen_params(
        hypothesis.parse_file(
            _twin_with(tmp_path, 'signal_delay_sessions = 0\nplacebo = "none"\nplacebo_seed = 0')
        ),
        settings,
    )
    assert explicit == twin
    assert frozen.fingerprint("momentum", explicit, date(2017, 1, 31)) == TWIN_FINGERPRINT
    canonical = frozen.canonical_frozen_set(explicit, "momentum")
    assert registry.params_sha256(canonical) == TWIN_PRE_LAB_PARAMS_SHA256


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("strategy.placebo", "shuffle"),
        ("strategy.placebo", "random_entry"),
        ("strategy.placebo_seed", 7),
        ("strategy.signal_delay_sessions", 1),
    ],
)
def test_a_non_default_shock_enters_the_canonical_set_and_the_fingerprint(
    key: str, value: Any
) -> None:
    """The other direction (quant-auditor on #1827): a shocked file is its own
    hypothesis, never H1's or the TWIN's. Built on a params dict past the T217c guard,
    which refuses the value through `Settings`."""
    settings = _defaults_settings()
    start = date(2017, 1, 31)
    for family, params in (
        ("momentum", _new_params(settings)),
        ("combined", _combined_params(settings)),
    ):
        shocked = {**params, key: value}
        canonical = frozen.canonical_frozen_set(shocked, family)
        assert canonical[key] == value
        assert {k: v for k, v in canonical.items() if k != key} == (
            frozen.canonical_frozen_set(params, family)
        )
        assert frozen.fingerprint(family, shocked, start) != frozen.fingerprint(
            family, params, start
        )
    twin = {**_new_params(settings), key: value}
    assert frozen.fingerprint("momentum", twin, start) != TWIN_FINGERPRINT


# --- the cost terms (backtest spec amendment #1792, T210) ----------------------------

COST_ENTRIES = (
    ("costs.spread_bps", 0.0, 29),
    ("costs.impact_coeff", 0.0, 29),
    ("costs.adv_sessions", 20, 29),
)


def test_cost_term_entries_are_last_and_pinned_by_value() -> None:
    """Appended after `universe.rank_by` (the table is append-only and
    `frozen_hash_matches` drops only a suffix), at schema version 29: T202a
    (#1818) takes 29 and lands first; T187's four chain entries and T211c's
    spin-off key follow them."""
    assert frozen.is_default(frozen.FROZEN_KEY_DEFAULTS[23:26], COST_ENTRIES)
    assert frozen.is_default(_BEFORE_IRRX[23:-16], COST_ENTRIES)


def test_post_registration_cost_keys_pinned_and_each_a_costs_table_key() -> None:
    """Append-only, beside `POST_REGISTRATION_OWN_KEYS` and disjoint from it."""
    assert frozenset(COST_KEYS) == frozen.POST_REGISTRATION_COST_KEYS
    table = {key for key, _default, _version in frozen.FROZEN_KEY_DEFAULTS}
    for key in frozen.POST_REGISTRATION_COST_KEYS:
        assert key in table
        assert key.partition(".")[0] == "costs"
    assert not frozen.POST_REGISTRATION_COST_KEYS & frozen.POST_REGISTRATION_OWN_KEYS
    assert not frozen.POST_REGISTRATION_COST_KEYS & frozen.LAB_BASELINE_FROZEN_KEYS


def test_higher_allowed_cost_keys_pinned() -> None:
    """The keys a ruled family's file may set higher than its rules' (a cost assumption
    may only get harsher); `adv_sessions` is not one."""
    assert (
        frozenset(
            {
                "costs.per_side_bps",
                "costs.spread_bps",
                "costs.impact_coeff",
                "costs.borrow_bps_per_year",
            }
        )
        == frozen.HIGHER_ALLOWED_COST_KEYS
    )


def test_cost_terms_are_fingerprint_keys_beside_the_base_cost() -> None:
    assert {"costs.per_side_bps", *COST_KEYS} <= set(frozen._FINGERPRINT_KEYS)
    assert "costs" not in frozen._FINGERPRINT_SECTIONS


def test_cost_terms_at_their_defaults_move_no_fingerprint_and_no_canonical_set() -> None:
    """H1's twin, the profitability and combined twins: the three keys are stored at
    their defaults and left out of the canonical set (`costs` is no family's own
    section), so a set stored with them reads as one stored before them."""
    settings = _defaults_settings()
    for family, params in (
        ("momentum", _new_params(settings)),
        ("oracle", _new_params(settings)),
        ("profitability", _prof_params(settings)),
        ("combined", _combined_params(settings)),
    ):
        start = date(2017, 1, 31)
        assert (
            params["costs.spread_bps"],
            params["costs.impact_coeff"],
            params["costs.adv_sessions"],
        ) == (0.0, 0.0, 20), family
        without = _before(params, COST_KEYS)
        assert frozen.fingerprint(family, params, start) == frozen.fingerprint(
            family, without, start
        )
        canonical = frozen.canonical_frozen_set(params, family)
        assert canonical == frozen.canonical_frozen_set(without, family)
        assert not set(COST_KEYS) & set(canonical)
    assert frozen.fingerprint("momentum", _new_params(settings), date(2017, 1, 31)) == (
        TWIN_FINGERPRINT
    )


def _twin_costs(tmp_path: Path, lines: str) -> Path:
    """The momentum fixture with `lines` added to its `[costs]` table."""
    text = FIXTURE.read_text()
    old = "per_side_bps = 15.0\n"
    assert old in text
    path = tmp_path / FIXTURE.name
    path.write_text(text.replace(old, f"{old}{lines}\n", 1))
    return path


def test_a_file_naming_the_three_defaults_is_the_twin(tmp_path: Path) -> None:
    from tradepartner.store import registry

    settings = _defaults_settings()
    twin = _new_params(settings)
    explicit = hypothesis.frozen_params(
        hypothesis.parse_file(
            _twin_costs(tmp_path, "spread_bps = 0.0\nimpact_coeff = 0.0\nadv_sessions = 20")
        ),
        settings,
    )
    assert explicit == twin
    assert registry.params_sha256(explicit) == registry.params_sha256(twin)
    assert frozen.fingerprint("momentum", explicit, date(2017, 1, 31)) == TWIN_FINGERPRINT
    assert frozen.canonical_frozen_set(explicit, "momentum") == frozen.canonical_frozen_set(
        twin, "momentum"
    )


@pytest.mark.parametrize(
    ("line", "key", "value"),
    [
        ("spread_bps = 5.0", "costs.spread_bps", 5.0),
        ("impact_coeff = 0.1", "costs.impact_coeff", 0.1),
        ("adv_sessions = 10", "costs.adv_sessions", 10),
    ],
)
def test_a_file_naming_a_term_is_a_new_fingerprint(
    tmp_path: Path, line: str, key: str, value: float
) -> None:
    """A survivor re-tested under a term is a new fingerprint (the lab registers a
    fingerprint at most once), its canonical set the twin's plus that one key."""
    settings = _defaults_settings()
    twin_canonical = frozen.canonical_frozen_set(_new_params(settings), "momentum")
    params = hypothesis.frozen_params(hypothesis.parse_file(_twin_costs(tmp_path, line)), settings)
    assert params[key] == value
    assert frozen.fingerprint("momentum", params, date(2017, 1, 31)) != TWIN_FINGERPRINT
    canonical = frozen.canonical_frozen_set(params, "momentum")
    assert canonical == {**twin_canonical, key: value}


# --- the successor-chain keys (#821, T187) ----------------------------------------------

CHAIN_ENTRIES = (
    ("master.chains", [], 31),
    ("master.chains_dismissed", [], 31),
    ("master.chain_window_sessions", 65, 31),
    ("master.chain_max_price_ratio", 1.15, 31),
)


def test_the_chain_entries_are_pinned_and_move_no_fingerprint() -> None:
    """The four keys enter the table at their config defaults (version 31), so a
    registration stored without them reads the same canonical set and fingerprint;
    a non-default chain list is a different frozen set."""
    table = {key: (default, version) for key, default, version in frozen.FROZEN_KEY_DEFAULTS}
    for key, default, version in CHAIN_ENTRIES:
        assert table[key] == (default, version), key
    settings = _defaults_settings()
    keys = CHAIN_KEYS
    assert frozen.is_default(_BEFORE_IRRX[-16:-12], CHAIN_ENTRIES)
    for family, params in (
        ("momentum", _new_params(settings)),
        ("combined", _combined_params(settings)),
    ):
        start = date(2017, 1, 31)
        without = _before(params, keys)
        assert frozen.fingerprint(family, params, start) == frozen.fingerprint(
            family, without, start
        )
        assert frozen.canonical_frozen_set(params, family) == frozen.canonical_frozen_set(
            without, family
        )
        chained = {**params, "master.chains": ["0001000010->0001000011@0001000011-24-000001"]}
        assert "master.chains" in frozen.canonical_frozen_set(chained, family)


# --- the opt-in `adjust.apply_spin_offs` key (backtest spec amendment #1917, T211c) ----

APPLY_SPIN_OFFS_KEY = "adjust.apply_spin_offs"


def test_apply_spin_offs_entry_is_pinned_by_value() -> None:
    """Appended at version 31 at its default; T238's buffer entry and T219's five
    `portfolio.*` entries follow it."""
    assert frozen.is_default(_BEFORE_IRRX[-12:-11], ((APPLY_SPIN_OFFS_KEY, False, 31),))


def test_post_registration_adjust_keys_pinned_and_each_an_adjust_table_key() -> None:
    """Append-only, disjoint from the other post-registration sets."""
    assert frozenset({APPLY_SPIN_OFFS_KEY}) == frozen.POST_REGISTRATION_ADJUST_KEYS
    table = {key for key, _default, _version in frozen.FROZEN_KEY_DEFAULTS}
    for key in frozen.POST_REGISTRATION_ADJUST_KEYS:
        assert key in table
        assert key.partition(".")[0] == "adjust"
    assert not frozen.POST_REGISTRATION_ADJUST_KEYS & frozen.POST_REGISTRATION_OWN_KEYS
    assert not frozen.POST_REGISTRATION_ADJUST_KEYS & frozen.POST_REGISTRATION_COST_KEYS
    assert not frozen.POST_REGISTRATION_ADJUST_KEYS & frozen.LAB_BASELINE_FROZEN_KEYS


def test_apply_spin_offs_is_a_fingerprint_key() -> None:
    assert APPLY_SPIN_OFFS_KEY in frozen._FINGERPRINT_KEYS
    assert "adjust" not in frozen._FINGERPRINT_SECTIONS


def test_apply_spin_offs_at_its_defaults_moves_no_fingerprint_and_no_canonical_set(
    settings: Settings,
) -> None:
    """H1's twin: the key is stored at its default and left out of the canonical
    set (`adjust` is no family's own section), so a set stored with it reads as
    one stored before it."""
    params = _new_params(settings)
    assert params[APPLY_SPIN_OFFS_KEY] is False
    without = {k: v for k, v in params.items() if k != APPLY_SPIN_OFFS_KEY}
    assert frozen.fingerprint("momentum", params, IN_SAMPLE_START) == frozen.fingerprint(
        "momentum", without, IN_SAMPLE_START
    )
    canonical = frozen.canonical_frozen_set(params, "momentum")
    assert canonical == frozen.canonical_frozen_set(without, "momentum")
    assert APPLY_SPIN_OFFS_KEY not in canonical


def _with_spin_offs(tmp_path: Path, source: Path, value: str) -> Path:
    """`source` with `apply_spin_offs = <value>` added to its `[adjust]` table."""
    text = source.read_text()
    assert "\n[adjust]\n" not in text
    text = text.replace("\n```\n", f"\n[adjust]\napply_spin_offs = {value}\n```\n", 1)
    path = tmp_path / "hypotheses" / f"{source.stem}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


def test_a_file_naming_the_default_is_the_twin(tmp_path: Path, settings: Settings) -> None:
    from tradepartner.store import registry

    twin = _new_params(settings)
    explicit = hypothesis.frozen_params(
        hypothesis.parse_file(_with_spin_offs(tmp_path, FIXTURE, "false")),
        settings,
    )
    assert explicit == twin
    assert registry.params_sha256(explicit) == registry.params_sha256(twin)
    assert frozen.fingerprint("momentum", explicit, IN_SAMPLE_START) == frozen.fingerprint(
        "momentum", twin, IN_SAMPLE_START
    )
    assert frozen.canonical_frozen_set(explicit, "momentum") == frozen.canonical_frozen_set(
        twin, "momentum"
    )


def test_a_file_naming_true_is_a_new_fingerprint(tmp_path: Path, settings: Settings) -> None:
    twin_canonical = frozen.canonical_frozen_set(_new_params(settings), "momentum")
    params = hypothesis.frozen_params(
        hypothesis.parse_file(_with_spin_offs(tmp_path, FIXTURE, "true")), settings
    )
    assert params[APPLY_SPIN_OFFS_KEY] is True
    assert frozen.fingerprint("momentum", params, IN_SAMPLE_START) != frozen.fingerprint(
        "momentum", _new_params(settings), IN_SAMPLE_START
    )
    canonical = frozen.canonical_frozen_set(params, "momentum")
    assert canonical == {**twin_canonical, APPLY_SPIN_OFFS_KEY: True}


# --- the `momentum` buy/hold buffer key (backtest spec amendment #657, T238) -----------


def test_buffer_entry_is_pinned_by_value() -> None:
    """Appended after the spin-off key, at the schema version current when it landed;
    T219's five `portfolio.*` entries follow it."""
    assert frozen.is_default(_BEFORE_IRRX[-11:-10], ((BUFFER_KEY, 0.0, 34),))
    assert BUFFER_KEY in hypothesis.frozen_keys()


def test_buffer_at_its_default_leaves_every_pinned_hash_and_set(tmp_path: Path) -> None:
    """Absent, `0.0` and a value equal to `top_fraction` (0.10 on the twin) are one
    hypothesis: the TWIN's fingerprint and canonical set, with no buffer key in the set."""
    from tradepartner.store import registry

    settings = _defaults_settings()
    twin = _new_params(settings)
    assert twin[BUFFER_KEY] == 0.0
    for line in (None, "hold_top_fraction = 0.0", "hold_top_fraction = 0.10"):
        params = hypothesis.frozen_params(
            hypothesis.parse_file(_twin_with(tmp_path, line)), settings
        )
        assert params == twin, line
        assert frozen.fingerprint("momentum", params, date(2017, 1, 31)) == TWIN_FINGERPRINT
        canonical = frozen.canonical_frozen_set(params, "momentum")
        assert BUFFER_KEY not in canonical
        assert registry.params_sha256(canonical) == TWIN_PRE_LAB_PARAMS_SHA256
    # H1 and `combined` keep their pinned fingerprints.
    parsed = hypothesis.parse_file(H1_FILE)
    h1 = hypothesis.frozen_params(parsed, settings)
    assert frozen.fingerprint("momentum", h1, parsed.in_sample_start) == H1_FINGERPRINT
    assert BUFFER_KEY not in frozen.canonical_frozen_set(_combined_params(settings), "combined")


def test_buffer_at_a_non_default_value_is_another_hypothesis(tmp_path: Path) -> None:
    from tradepartner.store import registry

    settings = _defaults_settings()
    twin = _new_params(settings)
    twin_canonical = frozen.canonical_frozen_set(twin, "momentum")
    start = date(2017, 1, 31)
    seen = {TWIN_FINGERPRINT}
    for value in ("0.20", "0.30"):
        params = hypothesis.frozen_params(
            hypothesis.parse_file(_twin_with(tmp_path, f"hold_top_fraction = {value}")), settings
        )
        assert params[BUFFER_KEY] == float(value)
        fingerprint = frozen.fingerprint("momentum", params, start)
        assert fingerprint not in seen
        seen.add(fingerprint)
        canonical = frozen.canonical_frozen_set(params, "momentum")
        assert canonical[BUFFER_KEY] == float(value)
        assert {k: v for k, v in canonical.items() if k != BUFFER_KEY} == twin_canonical
        assert registry.params_sha256(canonical) != TWIN_PRE_LAB_PARAMS_SHA256


# --- the `portfolio` section (backtest spec amendment #1872, T219) --------------------

PORTFOLIO_ENTRIES = (
    ("portfolio.side", "long_only", 34),
    ("portfolio.gross_exposure", 1.0, 34),
    ("portfolio.net_exposure", 1.0, 34),
    ("portfolio.short_min_price", 5.0, 34),
    ("portfolio.short_cover_weight", 0.10, 34),
)


def test_portfolio_entries_are_pinned_by_value() -> None:
    """Appended after T238's buffer entry (T221's two borrow entries follow them), at the
    schema version current when they landed, in the spec item 1 order."""
    assert frozen.is_default(_BEFORE_IRRX[-10:-5], PORTFOLIO_ENTRIES)
    for key, _default, _version in PORTFOLIO_ENTRIES:
        assert key in hypothesis.frozen_keys()


def test_post_registration_portfolio_keys_pinned_and_each_a_portfolio_table_key() -> None:
    """Append-only, disjoint from the other post-registration sets and the baseline."""
    assert frozenset(PORTFOLIO_KEYS) == frozen.POST_REGISTRATION_PORTFOLIO_KEYS
    table = {key for key, _default, _version in frozen.FROZEN_KEY_DEFAULTS}
    for key in frozen.POST_REGISTRATION_PORTFOLIO_KEYS:
        assert key in table
        assert key.partition(".")[0] == "portfolio"
    for other in (
        frozen.POST_REGISTRATION_OWN_KEYS,
        frozen.POST_REGISTRATION_COST_KEYS,
        frozen.POST_REGISTRATION_ADJUST_KEYS,
        frozen.LAB_BASELINE_FROZEN_KEYS,
    ):
        assert not frozen.POST_REGISTRATION_PORTFOLIO_KEYS & other


def test_portfolio_keys_are_fingerprint_keys() -> None:
    assert set(PORTFOLIO_KEYS) <= set(frozen._FINGERPRINT_KEYS)
    assert "portfolio" not in frozen._FINGERPRINT_SECTIONS


def test_portfolio_at_its_defaults_moves_no_canonical_set_or_fingerprint(
    settings: Settings,
) -> None:
    """`portfolio` is listed by no family, so every key is left out of the canonical set
    at its default and the twin's fingerprint is unchanged."""
    params = _new_params(settings)
    for key, default, _version in PORTFOLIO_ENTRIES:
        assert frozen.is_default(params[key], default), key
    without = _before(params, PORTFOLIO_KEYS)
    for family in ("momentum", "combined"):
        assert frozen.fingerprint(family, params, IN_SAMPLE_START) == frozen.fingerprint(
            family, without, IN_SAMPLE_START
        )
        assert frozen.canonical_frozen_set(params, family) == frozen.canonical_frozen_set(
            without, family
        )
        assert not set(PORTFOLIO_KEYS) & set(frozen.canonical_frozen_set(params, family))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("portfolio.side", "long_short"),
        ("portfolio.gross_exposure", 0.5),
        ("portfolio.net_exposure", 0.4),
        ("portfolio.short_min_price", 3.0),
        ("portfolio.short_cover_weight", 0.2),
        ("portfolio.max_weight", 0.1),
        ("portfolio.sizing", "inverse_vol"),
        ("portfolio.vol_lookback_sessions", 20),
    ],
)
def test_a_non_default_portfolio_key_is_kept_and_moves_the_fingerprint(
    settings: Settings, key: str, value: object
) -> None:
    """A changed portfolio key enters the canonical set and moves the fingerprint:
    a long/short variant has a new hypothesis identity."""
    params = _new_params(settings)
    twin_canonical = frozen.canonical_frozen_set(params, "momentum")
    twin_fingerprint = frozen.fingerprint("momentum", params, IN_SAMPLE_START)
    moved = {**params, key: value}
    assert frozen.canonical_frozen_set(moved, "momentum") == {**twin_canonical, key: value}
    assert frozen.fingerprint("momentum", moved, IN_SAMPLE_START) != twin_fingerprint


def test_the_three_construction_entries_are_last_and_pinned_by_value() -> None:
    """#3961's opt-in cap, sizing and volatility lookback: last in the table, at the
    current schema version, each a post-registration `portfolio.*` key."""
    assert frozen.is_default(
        frozen.FROZEN_KEY_DEFAULTS[-3:],
        (
            ("portfolio.max_weight", 0.0, 49),
            ("portfolio.sizing", "equal", 49),
            ("portfolio.vol_lookback_sessions", 63, 49),
        ),
    )


# --- the borrow keys (backtest spec amendment #1872, item 6; T221) ---------------------

BORROW_ENTRIES = (
    ("costs.borrow_bps_per_year", 0.0, 34),
    ("costs.borrow_sensitivity_bps", [], 34),
)


def test_borrow_entries_are_last_and_pinned_by_value() -> None:
    """Appended after T219's `portfolio.*` entries, at the current schema version (T328a's
    entry follows them); both are post-registration cost keys, the headline alone may
    only rise."""
    assert frozen.is_default(_BEFORE_IRRX[-5:-3], BORROW_ENTRIES)
    for key, _default, _version in BORROW_ENTRIES:
        assert key in hypothesis.frozen_keys()
        assert key in frozen.POST_REGISTRATION_COST_KEYS
        assert key in frozen._FINGERPRINT_KEYS
    assert "costs.borrow_bps_per_year" in frozen.HIGHER_ALLOWED_COST_KEYS
    assert "costs.borrow_sensitivity_bps" not in frozen.HIGHER_ALLOWED_COST_KEYS


def test_borrow_keys_at_their_defaults_move_no_canonical_set_or_fingerprint(
    settings: Settings,
) -> None:
    params = _new_params(settings)
    for key, default, _version in BORROW_ENTRIES:
        assert frozen.is_default(params[key], default), key
    without = _before(params, tuple(k for k, _d, _v in BORROW_ENTRIES))
    for family in ("momentum", "combined"):
        assert frozen.fingerprint(family, params, IN_SAMPLE_START) == frozen.fingerprint(
            family, without, IN_SAMPLE_START
        )
        assert frozen.canonical_frozen_set(params, family) == frozen.canonical_frozen_set(
            without, family
        )


@pytest.mark.parametrize(
    ("key", "value"),
    [("costs.borrow_bps_per_year", 30.0), ("costs.borrow_sensitivity_bps", [0.0, 300.0])],
)
def test_a_non_default_borrow_key_moves_the_fingerprint_but_not_the_promotion_identity(
    settings: Settings, key: str, value: object
) -> None:
    from tradepartner.backtest import promotion

    params = _new_params(settings)
    moved = {**params, key: value}
    assert frozen.fingerprint("momentum", moved, IN_SAMPLE_START) != frozen.fingerprint(
        "momentum", params, IN_SAMPLE_START
    )
    assert promotion.promotion_identity(
        "momentum", moved, IN_SAMPLE_START
    ) == promotion.promotion_identity("momentum", params, IN_SAMPLE_START)


# --- T328a: the delisting failure-return policy (data-foundation amendment #2670) ------

DELISTING_POLICY_KEY = "backtest.delisting_failure_return"


def test_delisting_policy_entry_is_last_and_pinned_by_value() -> None:
    """Appended after T221's borrow entries at schema version 45, at `none`."""
    assert frozen.is_default(_BEFORE_IRRX[-3:-2], ((DELISTING_POLICY_KEY, "none", 45),))
    assert DELISTING_POLICY_KEY in hypothesis.frozen_keys()


def test_split_dating_entry_is_last_and_pinned_by_value() -> None:
    """#3055: appended after T328a's entry at schema version 46, at `false` (today's rule);
    #3076's issuer-class entry follows it."""
    assert frozen.is_default(_BEFORE_IRRX[-2:-1], (("universe.shares_split_dating", False, 46),))
    assert "universe.shares_split_dating" in hypothesis.frozen_keys()


def test_post_registration_backtest_keys_pinned_and_disjoint() -> None:
    assert frozenset({DELISTING_POLICY_KEY}) == frozen.POST_REGISTRATION_BACKTEST_KEYS
    for other in (
        frozen.POST_REGISTRATION_OWN_KEYS,
        frozen.POST_REGISTRATION_COST_KEYS,
        frozen.POST_REGISTRATION_ADJUST_KEYS,
        frozen.POST_REGISTRATION_PORTFOLIO_KEYS,
        frozen.LAB_BASELINE_FROZEN_KEYS,
    ):
        assert not frozen.POST_REGISTRATION_BACKTEST_KEYS & other
    assert DELISTING_POLICY_KEY in frozen._FINGERPRINT_KEYS
    assert "backtest" not in frozen._FINGERPRINT_SECTIONS


@pytest.mark.parametrize(
    ("source", "family"),
    [(FIXTURE, "momentum"), (PROF_FIXTURE, "profitability"), (COMBINED_FIXTURE, "combined")],
)
def test_delisting_policy_at_none_moves_no_canonical_set_or_fingerprint(
    source: Path, family: str
) -> None:
    """A set stored with the key at `none` reads as one stored before it: same fingerprint,
    same canonical set, and the key is left out of the canonical set."""
    params = hypothesis.frozen_params(hypothesis.parse_file(source), _defaults_settings())
    assert params[DELISTING_POLICY_KEY] == "none"
    without = _before(params, DELISTING_POLICY_KEYS)
    start = hypothesis.parse_file(source).in_sample_start
    assert frozen.fingerprint(family, params, start) == frozen.fingerprint(family, without, start)
    canonical = frozen.canonical_frozen_set(params, family)
    assert canonical == frozen.canonical_frozen_set(without, family)
    assert DELISTING_POLICY_KEY not in canonical


def _with_delisting_policy(tmp_path: Path, value: str) -> Path:
    """The momentum fixture with `delisting_failure_return = <value>` in a `[backtest]`."""
    text = FIXTURE.read_text()
    assert "\n[backtest]\n" not in text
    text = text.replace("\n```\n", f'\n[backtest]\ndelisting_failure_return = "{value}"\n```\n', 1)
    path = tmp_path / "hypotheses" / f"{FIXTURE.stem}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


def test_a_file_naming_none_is_the_twin(tmp_path: Path) -> None:
    from tradepartner.store import registry

    settings = _defaults_settings()
    twin = _new_params(settings)
    explicit = hypothesis.frozen_params(
        hypothesis.parse_file(_with_delisting_policy(tmp_path, "none")), settings
    )
    assert explicit == twin
    assert registry.params_sha256(explicit) == registry.params_sha256(twin)


@pytest.mark.parametrize("value", ["failure_v1", "severe_v1"])
def test_a_nonzero_policy_is_kept_and_moves_the_fingerprint(tmp_path: Path, value: str) -> None:
    """Each grid row is its own hypothesis identity: kept in the canonical set and a new
    fingerprint, so each registration is a counted trial."""
    settings = _defaults_settings()
    twin = _new_params(settings)
    params = hypothesis.frozen_params(
        hypothesis.parse_file(_with_delisting_policy(tmp_path, value)), settings
    )
    assert params[DELISTING_POLICY_KEY] == value
    assert frozen.canonical_frozen_set(params, "momentum") == {
        **frozen.canonical_frozen_set(twin, "momentum"),
        DELISTING_POLICY_KEY: value,
    }
    assert frozen.fingerprint("momentum", params, IN_SAMPLE_START) != frozen.fingerprint(
        "momentum", twin, IN_SAMPLE_START
    )


def test_the_three_grid_rows_have_three_fingerprints() -> None:
    params = _new_params(_defaults_settings())
    prints = {
        frozen.fingerprint("momentum", {**params, DELISTING_POLICY_KEY: v}, IN_SAMPLE_START)
        for v in ("none", "failure_v1", "severe_v1")
    }
    assert len(prints) == 3


def test_live_settings_never_reach_a_registration(tmp_path: Path) -> None:
    """A post-registration key: a file that leaves it out freezes `none`, whatever the
    live `Settings` say."""
    live = Settings(
        _env_file=None,  # type: ignore[call-arg]
        universe=_PINNED_UNIVERSE,
        backtest={"delisting_failure_return": "severe_v1"},
    )
    params = hypothesis.frozen_params(hypothesis.parse_file(FIXTURE), live)
    assert params[DELISTING_POLICY_KEY] == "none"


# --- the `irrx` family (backtest spec amendment 2026-11-16, #3504, T414) --------------

IRRX_DEFAULTS = (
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
)
IRRX_FIXTURE = FIXTURE.with_name("fixture-irrx.md")


def test_the_fifteen_irrx_entries_are_last_and_pinned_by_value() -> None:
    assert frozen.is_default(_BEFORE_EXTERNAL[-15:], IRRX_DEFAULTS)
    assert frozen.FAMILY_SIGNAL_SECTIONS["irrx"] == "irrx"
    assert not any(k.startswith("irrx.") for k, _d, _v in _BEFORE_IRRX)


def test_irrx_keys_are_inert_for_every_other_family(settings: Settings) -> None:
    """An `irrx.*` key is never overlaid, stored or hashed for another family, so no
    existing canonical set, fingerprint or hash moves."""
    for family, params in (
        ("momentum", _new_params(settings)),
        ("profitability", _prof_params(settings)),
        ("combined", _combined_params(settings)),
    ):
        assert not any(k.startswith("irrx.") for k in frozen.frozen_values(_Record({}, family)))
        stray = {**params, "irrx.top_fraction": 0.9}
        assert frozen.canonical_frozen_set(stray, family) == frozen.canonical_frozen_set(
            params, family
        )
        assert frozen.fingerprint(family, stray, IN_SAMPLE_START) == frozen.fingerprint(
            family, params, IN_SAMPLE_START
        )


def test_irrx_canonical_set_keeps_its_fifteen_keys_and_no_other_signal_section(
    settings: Settings,
) -> None:
    params = hypothesis.frozen_params(hypothesis.parse_file(IRRX_FIXTURE), settings)
    canonical = frozen.canonical_frozen_set(params, "irrx")
    assert {k for k in canonical if k.startswith("irrx.")} == {k for k, _d, _v in IRRX_DEFAULTS}
    assert not any(k.startswith(("strategy.", "profitability.", "combined.")) for k in canonical)
    moved = {**params, "irrx.top_fraction": 0.3}
    assert frozen.fingerprint("irrx", moved, IN_SAMPLE_START) != frozen.fingerprint(
        "irrx", params, IN_SAMPLE_START
    )


EXTERNAL_DEFAULTS = (
    ("external.path", "", 49),
    ("external.sha256", "", 49),
    ("external.row_count", 0, 49),
    ("external.top_fraction", 1.0, 49),
    ("external.weighting", "equal", 49),
)


def test_the_five_external_entries_precede_the_portfolio_rows_and_pinned_by_value() -> None:
    """#3912 item 1: the `external` section's keys, pinned so a default edit cannot move
    a stored external fingerprint unnoticed."""
    assert frozen.is_default(frozen.FROZEN_KEY_DEFAULTS[-8:-3], EXTERNAL_DEFAULTS)
    assert frozen.FAMILY_SIGNAL_SECTIONS["external"] == "external"
    assert not any(k.startswith("external.") for k, _d, _v in _BEFORE_EXTERNAL)


def test_external_keys_are_inert_for_every_other_family() -> None:
    for family in ("momentum", "profitability", "combined", "irrx"):
        assert "external" in frozen.inert_sections(family)
