"""Tests for `tradepartner.backtest.hypothesis` (spec req 10, plan T35).

Pre-registration freezes parameters: the hypothesis file is the source of truth for
the keys it names, the live `Settings` fill the rest of the spec's frozen list at
registration, and a run reads the frozen values back, never the live ones, so no
environment variable can move a registered hypothesis's holdout or threshold.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conftest import mark_pre_lab

from tradepartner import config
from tradepartner.backtest import frozen, hypothesis
from tradepartner.backtest.hypothesis import HypothesisFileError, LabRegistrationError
from tradepartner.config import FORBIDDEN_AXIS_PREFIXES, Settings
from tradepartner.store import lab_registry, registry, schema
from tradepartner.store.db import utc_now
from tradepartner.store.lab_schema import is_lab_initialised

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "hypotheses" / "fixture-momentum.md"
SLUG = "fixture-momentum"
PROF_FIXTURE = FIXTURE.with_name("fixture-profitability.md")
PROF_SLUG = "fixture-profitability"
COMBINED_FIXTURE = FIXTURE.with_name("fixture-combined.md")
COMBINED_SLUG = "fixture-combined"

# Spec req 10: the frozen sections (every key) and the single frozen keys.
FROZEN_SECTIONS = (
    "combined",
    "strategy",
    "profitability",
    "schedule",
    "universe",
    "costs",
    "backtest",
    "adjust",
    "master",
    "gap",
    "holdout",
    "metrics",
    "portfolio",
    "irrx",
    "external",
)
FROZEN_SINGLE_KEYS = ("execution.fill_price", "benchmarks", "alpaca.historical_feed")
#: T210's post-registration `costs.*` keys (#1792): frozen, never required of a file.
LATE_COST_KEYS = frozenset(
    {
        "costs.spread_bps",
        "costs.impact_coeff",
        "costs.adv_sessions",
        "costs.borrow_bps_per_year",
        "costs.borrow_sensitivity_bps",
    }
)


def _spec_frozen_keys() -> set[str]:
    keys = set(FROZEN_SINGLE_KEYS)
    for section in FROZEN_SECTIONS:
        model = type(getattr(Settings(_env_file=None), section))
        keys.update(f"{section}.{name}" for name in model.model_fields)
    return keys


@pytest.fixture
def conn(tmp_path: Path) -> duckdb.DuckDBPyConnection:
    """A registry on a temp file that is not `settings.store.path`."""
    connection = duckdb.connect(str(tmp_path / "scratch.duckdb"))
    schema.init_schema(connection)
    return connection


def _copy(tmp_path: Path, text: str | None = None) -> Path:
    """The fixture (or `text`) at `<tmp>/hypotheses/fixture-momentum.md`."""
    path = tmp_path / "hypotheses" / f"{SLUG}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text if text is not None else FIXTURE.read_text())
    return path


def _without_line(line: str) -> str:
    text = FIXTURE.read_text()
    assert f"\n{line}\n" in text, line
    return text.replace(f"\n{line}\n", "\n", 1)


def _register(
    conn: duckdb.DuckDBPyConnection, path: Path, settings: Settings
) -> registry.HypothesisRecord:
    return hypothesis.register(conn, path, registered_by="test", settings=settings)


# --- parsing -----------------------------------------------------------------


def test_fixture_file_parses(settings: Settings) -> None:
    parsed = hypothesis.parse_file(FIXTURE)
    assert parsed.slug == SLUG
    assert parsed.family == "momentum"
    assert parsed.title == "Fixture 12-1 momentum"
    assert parsed.in_sample_start == date(2017, 1, 31)
    assert parsed.holdout_start == date(2023, 1, 3)
    assert parsed.holdout_end == date(2025, 12, 31)
    assert parsed.doc_sha256 == sha256(FIXTURE.read_bytes()).hexdigest()
    assert parsed.file_params["strategy.top_fraction"] == 0.10
    assert parsed.file_params["costs.sensitivity_per_side_bps"] == [0.0, 30.0, 60.0, 100.0]
    assert parsed.file_params["gap.count_share_threshold"] == 0.05


def test_fixture_file_names_every_required_key() -> None:
    parsed = hypothesis.parse_file(FIXTURE)
    required = hypothesis.required_keys("momentum")
    assert {"holdout.start", "holdout.end"} <= required
    assert {
        k for k in _spec_frozen_keys() if k.startswith(("strategy.", "costs."))
    } - frozen.POST_REGISTRATION_OWN_KEYS - LATE_COST_KEYS <= required
    assert required <= set(parsed.file_params)


@pytest.mark.parametrize(
    "line",
    [
        "end = 2025-12-31",  # holdout.end
        "start = 2023-01-03",  # holdout.start
        "in_sample_start = 2017-01-31",
        "commission_per_order = 0.0",  # a costs.* key
        "sensitivity_per_side_bps = [0.0, 30.0, 60.0, 100.0]",
        "top_fraction = 0.10",  # a strategy.* key
        "signal_total_return = true",
    ],
)
def test_file_missing_a_required_key_is_refused(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings, line: str
) -> None:
    path = _copy(tmp_path, _without_line(line))
    with pytest.raises(HypothesisFileError, match="missing"):
        _register(conn, path, settings)
    assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (0,)


def test_holdout_never_comes_from_live_settings(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection
) -> None:
    live = Settings(_env_file=None, holdout={"start": "2023-01-03", "end": "2025-12-31"})
    path = _copy(tmp_path, _without_line("end = 2025-12-31"))
    with pytest.raises(HypothesisFileError, match=r"holdout\.end"):
        _register(conn, path, live)


@pytest.mark.parametrize(
    ("addition", "match"),
    [
        ('\n[store]\npath = "elsewhere.duckdb"\n', r"store\.path"),
        ('\n[hypotheses]\nfamilies = ["momentum"]\n', r"hypotheses\.families"),
        ('\n[execution]\nfill_price = "open"\nslippage = 1\n', r"execution\.slippage"),
        ("\n[strategy.extra]\nx = 1\n", r"strategy\.extra\.x"),
        ("\nnote = 'x'\n", "note"),
    ],
)
def test_keys_outside_the_frozen_list_are_refused(
    tmp_path: Path, addition: str, match: str
) -> None:
    text = FIXTURE.read_text().replace("\n```\n", addition + "```\n", 1)
    with pytest.raises(HypothesisFileError, match=match):
        hypothesis.parse_file(_copy(tmp_path, text))


def test_file_needs_exactly_one_parameter_block(tmp_path: Path) -> None:
    text = FIXTURE.read_text()
    no_block = text.replace("```toml hypothesis", "```toml", 1)
    with pytest.raises(HypothesisFileError, match="parameter block"):
        hypothesis.parse_file(_copy(tmp_path, no_block))
    block = text[text.index("```toml hypothesis") :]
    block = block[: block.index("\n```\n") + 5]
    with pytest.raises(HypothesisFileError, match="parameter block"):
        hypothesis.parse_file(_copy(tmp_path, text + "\n" + block))


def test_slug_must_match_the_file_name(tmp_path: Path) -> None:
    path = tmp_path / "other-name.md"
    path.write_text(FIXTURE.read_text())
    with pytest.raises(HypothesisFileError, match="slug"):
        hypothesis.parse_file(path)


@pytest.mark.parametrize(
    ("old", "new", "match"),
    [
        ("start = 2023-01-03", 'start = "2023-01-03"', r"holdout\.start"),
        ("in_sample_start = 2017-01-31", "in_sample_start = 2023-06-30", "in_sample_start"),
        ("end = 2025-12-31", "end = 2025-12-31T00:00:00Z", r"holdout\.end"),
        ('title = "Fixture 12-1 momentum"', "title = 3", "title"),
    ],
)
def test_malformed_values_are_refused(tmp_path: Path, old: str, new: str, match: str) -> None:
    with pytest.raises(HypothesisFileError, match=match):
        hypothesis.parse_file(_copy(tmp_path, FIXTURE.read_text().replace(old, new, 1)))


def test_out_of_range_value_is_refused(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    path = _copy(tmp_path, FIXTURE.read_text().replace("top_fraction = 0.10", "top_fraction = 2"))
    with pytest.raises(HypothesisFileError, match="top_fraction"):
        _register(conn, path, settings)


# --- the frozen set ------------------------------------------------------------


def test_frozen_set_is_exactly_the_spec_key_list(settings: Settings) -> None:
    frozen = hypothesis.frozen_params(hypothesis.parse_file(FIXTURE), settings)
    # A momentum registration stores no `profitability.*` key (amendment #720, T85) and
    # no `combined.*` key (an unlisted section is inert, ADR 0014 point 2).
    assert set(frozen) == {
        k
        for k in _spec_frozen_keys()
        if not k.startswith(("profitability.", "combined.", "irrx.", "external."))
    }
    assert set(hypothesis.frozen_keys()) == _spec_frozen_keys()
    for key in (
        "metrics.risk_free_rate",
        "metrics.red_flag_excess_cagr_pp",
        "master.static_columns",
        "master.transfer_window_sessions",
        "benchmarks",
        "alpaca.historical_feed",
        "execution.fill_price",
        "holdout.start",
        "holdout.end",
    ):
        assert key in frozen
    for key in ("store.path", "hypotheses.families", "ingest.max_missing_share", "in_sample_start"):
        assert key not in frozen


def test_frozen_values_are_json_normalized(settings: Settings) -> None:
    frozen = hypothesis.frozen_params(hypothesis.parse_file(FIXTURE), settings)
    assert frozen["holdout.start"] == "2023-01-03"
    assert frozen["holdout.end"] == "2025-12-31"
    assert frozen["universe.exclude_sic_ranges"] == []
    named = Settings(_env_file=None, universe={"exclude_sic_ranges": [[4900, 4999]]})
    stored = hypothesis.frozen_params(hypothesis.parse_file(FIXTURE), named)
    assert stored["universe.exclude_sic_ranges"] == [[4900, 4999]]
    assert frozen["universe.min_price"] == 5.0
    assert isinstance(frozen["universe.min_price"], float)


def test_integer_written_for_a_float_key_hashes_like_the_float(
    tmp_path: Path, settings: Settings
) -> None:
    as_float = hypothesis.frozen_params(hypothesis.parse_file(FIXTURE), settings)
    text = FIXTURE.read_text().replace("per_side_bps = 15.0", "per_side_bps = 15")
    as_int = hypothesis.frozen_params(hypothesis.parse_file(_copy(tmp_path, text)), settings)
    assert registry.params_sha256(as_int) == registry.params_sha256(as_float)


def test_file_values_win_over_settings_and_settings_fill_the_rest() -> None:
    live = Settings(
        _env_file=None,
        strategy={"top_fraction": 0.5},
        gap={"count_share_threshold": 0.9},
        universe={"top_n_by_cap": 500},
        benchmarks=["QQQ"],
    )
    frozen = hypothesis.frozen_params(hypothesis.parse_file(FIXTURE), live)
    assert frozen["strategy.top_fraction"] == 0.10
    assert frozen["gap.count_share_threshold"] == 0.05
    assert frozen["universe.top_n_by_cap"] == 500
    assert frozen["benchmarks"] == ["QQQ"]


# --- registration --------------------------------------------------------------


def test_register_stores_file_hash_and_frozen_set(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    record = _register(conn, FIXTURE, settings)
    frozen = hypothesis.frozen_params(hypothesis.parse_file(FIXTURE), settings)
    assert record.slug == SLUG
    assert record.family == "momentum"
    assert record.title == "Fixture 12-1 momentum"
    assert record.doc_sha256 == sha256(FIXTURE.read_bytes()).hexdigest()
    assert record.params == frozen
    assert record.params_sha256 == registry.params_sha256(frozen)
    assert (record.in_sample_start, record.holdout_start, record.holdout_end) == (
        date(2017, 1, 31),
        date(2023, 1, 3),
        date(2025, 12, 31),
    )
    assert record.registered_by == "test"


def test_unchanged_file_registers_once(conn: duckdb.DuckDBPyConnection, settings: Settings) -> None:
    first = _register(conn, FIXTURE, settings)
    again = _register(conn, FIXTURE, settings)
    assert again.hypothesis_id == first.hypothesis_id
    assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (1,)


def test_a_prose_only_edit_is_refused_and_writes_nothing(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """Strategy-lab T104c: a prose-only edit (same slug and fingerprint, new doc hash) is
    refused in every state, here on a store without the lab tables. Before T104c it was
    a second registration (the Phase 3 duplicates spec req 13 grandfathers)."""
    path = _copy(tmp_path)
    _register(conn, path, settings)
    path.write_text(path.read_text() + "\nA prose edit outside the parameter block.\n")
    with pytest.raises(hypothesis.ProseOnlyEditError, match="prose-only"):
        _register(conn, path, settings)
    assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (1,)


def test_a_changed_frozen_value_is_a_new_hypothesis(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    path = _copy(tmp_path)
    first = _register(conn, path, settings)
    path.write_text(path.read_text().replace("top_fraction = 0.10", "top_fraction = 0.15"))
    second = _register(conn, path, settings)
    assert second.hypothesis_id > first.hypothesis_id
    assert second.params_sha256 != first.params_sha256


def test_a_slug_moved_between_families_is_refused_not_a_prose_only_edit(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """#1247: `same_set` compared the window and the canonical frozen set but not the
    family. `momentum` and `oracle` list the same `strategy` section, so their canonical
    sets compare equal; a file that keeps its slug and changes `family` must be refused
    as a move between families, never accepted as a prose-only edit or as the other
    family's record."""
    path = _copy(tmp_path)
    first = _register(conn, path, settings)
    assert first.family == "momentum"
    path.write_text(path.read_text().replace('family = "momentum"', 'family = "oracle"', 1))
    with pytest.raises(registry.RegistryError, match="cannot move"):
        _register(conn, path, settings)
    assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (1,)


def test_reverting_to_an_older_registration_is_refused(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """`load_frozen` runs the latest registration of a slug, so re-registering an
    older file must not report the older record as what will run."""
    path = _copy(tmp_path)
    original = path.read_text()
    first = _register(conn, path, settings)
    path.write_text(original.replace("top_fraction = 0.10", "top_fraction = 0.20"))
    second = _register(conn, path, settings)
    path.write_text(original)
    with pytest.raises(HypothesisFileError, match="not the latest"):
        _register(conn, path, settings)
    assert second.hypothesis_id > first.hypothesis_id
    assert hypothesis.load_frozen(conn, SLUG, settings=settings).strategy.top_fraction == 0.20


def test_different_live_settings_give_a_new_hypothesis(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    first = _register(conn, FIXTURE, settings)
    other = settings.model_copy(
        update={"universe": settings.universe.model_copy(update={"top_n_by_cap": 500})}
    )
    second = _register(conn, FIXTURE, other)
    assert second.hypothesis_id != first.hypothesis_id
    assert second.params_sha256 != first.params_sha256


def test_family_outside_the_list_is_refused(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    text = FIXTURE.read_text().replace('family = "momentum"', 'family = "value"', 1)
    # Since T128 (ADR 0014 point 2), parse_file refuses an unlisted family itself (no
    # inherit-momentum fallback through `inert_sections`), rather than letting it reach
    # the registry's `hypotheses.families` check.
    with pytest.raises(HypothesisFileError, match="FAMILIES"):
        _register(conn, _copy(tmp_path, text), settings)
    assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (0,)


# --- load_frozen ---------------------------------------------------------------


def test_unregistered_slug_is_refused(conn: duckdb.DuckDBPyConnection, settings: Settings) -> None:
    with pytest.raises(registry.UnknownHypothesis):
        hypothesis.load_frozen(conn, "never-registered", settings=settings)


def test_load_frozen_returns_the_frozen_values(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    record = _register(conn, FIXTURE, settings)
    frozen = hypothesis.load_frozen(conn, SLUG, settings=settings)
    assert frozen.holdout.start == date(2023, 1, 3)
    assert frozen.holdout.end == date(2025, 12, 31)
    assert frozen.strategy.top_fraction == 0.10
    assert hypothesis.frozen_params_of(frozen, family="momentum") == record.params
    # Keys outside the frozen list stay live.
    assert frozen.store.path == settings.store.path


@pytest.mark.parametrize(
    ("env", "value", "read"),
    [
        ("HOLDOUT__START", "2020-01-02", lambda s: s.holdout.start),
        ("GAP__COUNT_SHARE_THRESHOLD", "0.5", lambda s: s.gap.count_share_threshold),
        ("STRATEGY__TOP_FRACTION", "0.5", lambda s: s.strategy.top_fraction),
        (
            "ADJUST__MAX_PRIOR_CLOSE_GAP_SESSIONS",
            "9",
            lambda s: s.adjust.max_prior_close_gap_sessions,
        ),
        ("BENCHMARKS", '["QQQ"]', lambda s: s.benchmarks),
        ("ALPACA__HISTORICAL_FEED", "iex", lambda s: s.alpaca.historical_feed),
        ("UNIVERSE__TOP_N_BY_CAP", "500", lambda s: s.universe.top_n_by_cap),
    ],
)
def test_frozen_values_survive_environment_overrides(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env: str,
    value: str,
    read: object,
) -> None:
    assert callable(read)
    _register(conn, FIXTURE, settings)
    registered = read(hypothesis.load_frozen(conn, SLUG, settings=settings))

    monkeypatch.setenv(env, value)
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(tmp_path / "no.env"))
    live = Settings()
    assert read(live) != registered, "the override must change the live value"
    assert read(hypothesis.load_frozen(conn, SLUG, settings=live)) == registered
    assert read(hypothesis.load_frozen(conn, SLUG)) == registered


@pytest.mark.parametrize(
    ("env", "read"),
    [
        ("STRATEGY__PLACEBO", lambda s: s.strategy.placebo),
        ("STRATEGY__SIGNAL_DELAY_SESSIONS", lambda s: s.strategy.signal_delay_sessions),
        ("STRATEGY__HOLD_TOP_FRACTION", lambda s: s.strategy.hold_top_fraction),
    ],
)
def test_inert_strategy_section_is_not_taken_from_live_settings(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env: str,
    read: object,
) -> None:
    """#3322: a profitability run takes no live `strategy.*` value (the section is inert
    for it): the run's effective params sit at the model defaults and its fingerprint
    is the env-clean run's."""
    assert callable(read)
    record = _register(conn, PROF_FIXTURE, settings)
    clean = read(hypothesis.load_frozen(conn, PROF_SLUG, settings=settings))
    values = {
        "STRATEGY__PLACEBO": "shuffle",
        "STRATEGY__SIGNAL_DELAY_SESSIONS": "2",
        "STRATEGY__HOLD_TOP_FRACTION": "0.2",
    }
    monkeypatch.setenv(env, values[env])
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(tmp_path / "no.env"))
    live = Settings()
    assert read(live) != clean, "the override must change the live value"
    loaded = hypothesis.load_frozen(conn, PROF_SLUG, settings=live)
    assert read(loaded) == clean
    assert loaded.strategy == type(loaded.strategy)()
    assert frozen.fingerprint(
        "profitability",
        hypothesis.frozen_params_of(loaded, family="profitability"),
        record.in_sample_start,
    ) == frozen.fingerprint("profitability", record.params, record.in_sample_start)


def test_load_frozen_refuses_tampered_params(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    record = _register(conn, FIXTURE, settings)
    # The registry exposes no UPDATE; a hand edit of the store is what this guards.
    conn.execute(
        "UPDATE hypotheses SET params_json = replace(params_json, ?, ?) WHERE hypothesis_id = ?",
        ['"strategy.top_fraction":0.1', '"strategy.top_fraction":0.2', record.hypothesis_id],
    )
    with pytest.raises(HypothesisFileError, match="hash"):
        hypothesis.load_frozen(conn, SLUG, settings=settings)


def test_load_frozen_refuses_a_stale_key_set(
    conn: duckdb.DuckDBPyConnection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(conn, FIXTURE, settings)
    monkeypatch.setattr(
        hypothesis, "frozen_keys", lambda: (*hypothesis.FROZEN_SINGLE_KEYS, "backtest.new_key")
    )
    with pytest.raises(HypothesisFileError, match="frozen key set"):
        hypothesis.load_frozen(conn, SLUG, settings=settings)


# --- frozen-key defaults (strategy-lab T96) ----------------------------------


def test_a_new_file_stores_both_schedule_keys(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    record = _register(conn, FIXTURE, settings)
    assert record.params["schedule.rebalance_cadence"] == "month_end"
    assert record.params["schedule.signal_anchor"] == "month_end"


def test_load_frozen_on_the_pre_lab_fixture_twin(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """A registration stored without `schedule.*` (as before the lab) runs, reads
    `month_end` for both keys, and keeps its stored hash."""
    parsed = hypothesis.parse_file(FIXTURE)
    params = {
        k: v
        for k, v in hypothesis.frozen_params(parsed, settings).items()
        if not k.startswith(("schedule.", "gap.stale_listing_sessions"))
    }
    record = registry.register_hypothesis(
        conn,
        slug=parsed.slug,
        family=parsed.family,
        title=parsed.title,
        doc_path=FIXTURE.as_posix(),
        doc_sha256=parsed.doc_sha256,
        params=params,
        in_sample_start=parsed.in_sample_start,
        holdout_start=parsed.holdout_start,
        holdout_end=parsed.holdout_end,
        registered_by="test",
        settings=settings,
    )
    live = settings.model_copy(
        update={"schedule": settings.schedule.model_copy(update={"rebalance_cadence": "daily"})}
    )
    loaded = hypothesis.load_frozen(conn, SLUG, settings=live)
    assert loaded.schedule.rebalance_cadence == "month_end"
    assert loaded.schedule.signal_anchor == "month_end"
    assert registry.get_hypothesis(conn, SLUG).params_sha256 == record.params_sha256
    assert registry.params_sha256(params) == record.params_sha256


# --- the `profitability` family (backtest spec amendment #720, T85) -----------


def _prof_copy(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "hypotheses" / f"{PROF_SLUG}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


def test_profitability_file_registers_without_strategy_keys(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    parsed = hypothesis.parse_file(PROF_FIXTURE)
    assert hypothesis.required_keys("profitability") <= set(parsed.file_params)
    assert {
        k for k in _spec_frozen_keys() if k.startswith(("profitability.", "costs."))
    } - LATE_COST_KEYS <= (hypothesis.required_keys("profitability"))
    record = _register(conn, PROF_FIXTURE, settings)
    assert record.family == "profitability"
    assert not any(k.startswith("strategy.") for k in record.params)
    assert record.params["profitability.top_fraction"] == 0.2
    stored = conn.execute(
        "SELECT params_json FROM hypotheses WHERE hypothesis_id = ?", [record.hypothesis_id]
    ).fetchone()
    assert stored is not None and '"strategy.' not in stored[0]
    assert set(record.params) == {
        k
        for k in _spec_frozen_keys()
        if not k.startswith(("strategy.", "combined.", "irrx.", "external."))
    }


@pytest.mark.parametrize("line", ["top_fraction = 0.2", "max_fact_age_days = 548"])
def test_profitability_file_missing_its_key_is_refused(tmp_path: Path, line: str) -> None:
    text = PROF_FIXTURE.read_text().replace(f"\n{line}\n", "\n", 1)
    with pytest.raises(HypothesisFileError, match="missing"):
        hypothesis.parse_file(_prof_copy(tmp_path, text))


def test_profitability_file_naming_a_strategy_key_is_refused(tmp_path: Path) -> None:
    added = "\n[strategy]\nskip_months = 1\n\n[costs]\n"
    text = PROF_FIXTURE.read_text().replace("\n[costs]\n", added, 1)
    with pytest.raises(HypothesisFileError, match=r"strategy\.skip_months"):
        hypothesis.parse_file(_prof_copy(tmp_path, text))


def test_momentum_file_naming_a_profitability_key_is_refused(tmp_path: Path) -> None:
    added = "\n[profitability]\ntop_fraction = 0.1\n\n[costs]\n"
    text = FIXTURE.read_text().replace("\n[costs]\n", added, 1)
    with pytest.raises(HypothesisFileError, match=r"profitability\.top_fraction"):
        hypothesis.parse_file(_copy(tmp_path, text))


def test_profitability_registration_ignores_live_strategy_settings(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """An unchanged B3-style file re-registers as a no-op whatever the live momentum
    keys, and a run of it takes the `strategy.*` model defaults, not the live values
    (#3322: the engine reads that section whatever the family)."""
    first = _register(conn, PROF_FIXTURE, settings)
    live = settings.model_copy(
        update={"strategy": settings.strategy.model_copy(update={"top_fraction": 0.5})}
    )
    again = _register(conn, PROF_FIXTURE, live)
    assert again.hypothesis_id == first.hypothesis_id
    assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (1,)
    loaded = hypothesis.load_frozen(conn, PROF_SLUG, settings=live)
    assert loaded.profitability.top_fraction == 0.2
    assert loaded.strategy == type(loaded.strategy)()
    assert hypothesis.frozen_hash_matches(loaded, first.params_sha256, family="profitability")
    assert hypothesis.frozen_params_of(loaded, family="profitability") == first.params


# --- the `combined` family (hypothesis backlog B4; ADR 0014 point 6, T130) ------


def _combined_copy(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "hypotheses" / f"{COMBINED_SLUG}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


def test_combined_file_names_and_freezes_both_sub_signal_keys(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """A `combined` file names every `combined.*`, `strategy.*` and `profitability.*` key
    and its registration freezes all three sections, with no inert section."""
    parsed = hypothesis.parse_file(COMBINED_FIXTURE)
    required = hypothesis.required_keys("combined")
    assert {"holdout.start", "holdout.end"} <= required
    assert {
        k
        for k in _spec_frozen_keys()
        if k.startswith(("combined.", "strategy.", "profitability.", "costs."))
    } - frozen.POST_REGISTRATION_OWN_KEYS - LATE_COST_KEYS <= required
    assert required <= set(parsed.file_params)
    assert frozen.inert_sections("combined") == {"irrx", "external"}  # later families' sections
    record = _register(conn, COMBINED_FIXTURE, settings)
    assert record.family == "combined"
    assert record.params["combined.top_fraction"] == 0.2
    assert record.params["strategy.formation_months"] == 12
    assert record.params["profitability.max_fact_age_days"] == 548
    assert set(record.params) == set(hypothesis.family_frozen_keys("combined"))


def test_combined_file_missing_a_strategy_key_is_refused_as_incomplete(tmp_path: Path) -> None:
    """`strategy` is one of `combined`'s listed sections, so its keys are required, not
    another family's': the refusal is `required keys missing`, not an inert-section one."""
    text = COMBINED_FIXTURE.read_text().replace("\nformation_months = 12\n", "\n", 1)
    with pytest.raises(HypothesisFileError, match="missing") as excinfo:
        hypothesis.parse_file(_combined_copy(tmp_path, text))
    assert "strategy.formation_months" in str(excinfo.value)
    assert "another family" not in str(excinfo.value)


@pytest.mark.parametrize(
    "dropped",
    # The pre-lab twin also predates `gap.stale_listing_sessions` (#1199) and
    # `strategy.turnover_top_fraction` (#1358), as H1 does.
    [
        ("profitability.",),
        (
            "schedule.",
            "profitability.",
            "gap.stale_listing_sessions",
            "strategy.turnover_top_fraction",
            "metrics.risk_free_source",
            "metrics.risk_free_series",
            "metrics.risk_free_basis",
            "strategy.hold_sessions",
            "strategy.hold_target_names",
            "strategy.rebalance_band",
            "universe.rank_by",
            "costs.spread_bps",
            "costs.impact_coeff",
            "costs.adv_sessions",
            "strategy.signal_delay_sessions",
            "strategy.placebo",
            "strategy.placebo_seed",
            "master.chains",
            "master.chains_dismissed",
            "master.chain_window_sessions",
            "master.chain_max_price_ratio",
            "adjust.apply_spin_offs",
            "strategy.hold_top_fraction",
            "backtest.delisting_failure_return",
            "universe.shares_split_dating",
            "universe.exclude_issuer_classes",
            "portfolio.",
            "costs.borrow",
        ),
    ],
    ids=["today", "pre-lab"],
)
def test_h1_twin_registered_before_t85_still_loads_and_verifies(
    conn: duckdb.DuckDBPyConnection, settings: Settings, dropped: tuple[str, ...]
) -> None:
    """H1's fixture twin, stored before T85 (no `profitability.*`; the pre-lab twin, as
    the owner's H1 is, also without `schedule.*`), loads at its stored hash with the
    section's model defaults, `frozen_hash_matches` (what `record_results` checks) holds,
    and `hypothesis register` on the unchanged file writes nothing new."""
    parsed = hypothesis.parse_file(FIXTURE)
    # #3076: a registration from before these entries predates the issuer-class key
    # too, so it reads the key's table default `[]` (the live default excludes).
    settings = settings.model_copy(
        update={"universe": settings.universe.model_copy(update={"exclude_issuer_classes": []})}
    )
    params = {
        k: v
        for k, v in hypothesis.frozen_params(parsed, settings).items()
        if not k.startswith(dropped)
    }
    record = registry.register_hypothesis(
        conn,
        slug=parsed.slug,
        family=parsed.family,
        title=parsed.title,
        doc_path=FIXTURE.as_posix(),
        doc_sha256=parsed.doc_sha256,
        params=params,
        in_sample_start=parsed.in_sample_start,
        holdout_start=parsed.holdout_start,
        holdout_end=parsed.holdout_end,
        registered_by="test",
        settings=settings,
    )
    live = settings.model_copy(
        update={"profitability": settings.profitability.model_copy(update={"top_fraction": 0.5})}
    )
    loaded = hypothesis.load_frozen(conn, SLUG, settings=live)
    # Momentum never reads the section: model defaults, not live (#3322).
    assert loaded.profitability == type(loaded.profitability)()
    assert registry.get_hypothesis(conn, SLUG).params_sha256 == record.params_sha256
    assert hypothesis.frozen_hash_matches(loaded, record.params_sha256, family="momentum")
    if dropped == ("profitability.",):
        assert _register(conn, FIXTURE, live).hypothesis_id == record.hypothesis_id
        assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (1,)


def test_frozen_hash_matches_compares_a_table_default_by_type(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """#1022: a live `True` is not a table default of `1`, so a registration stored
    without that key does not match live settings that would run `True`."""
    from tradepartner.backtest import frozen

    key = "universe.liquidity_rule_enabled"
    params = hypothesis.frozen_params_of(settings, family="momentum")
    assert params[key] is True
    without = registry.params_sha256({k: v for k, v in params.items() if k != key})
    monkeypatch.setattr(frozen, "FROZEN_KEY_DEFAULTS", ((key, True, 99),))
    assert hypothesis.frozen_hash_matches(settings, without, family="momentum")
    monkeypatch.setattr(frozen, "FROZEN_KEY_DEFAULTS", ((key, 1, 99),))
    assert not hypothesis.frozen_hash_matches(settings, without, family="momentum")


def test_frozen_hash_matches_drops_only_an_at_default_suffix(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """A later table key at its default is dropped even when an earlier one is not; the
    earlier one stays in the hash at its live value."""
    from tradepartner.backtest import frozen

    first, second = "universe.liquidity_rule_enabled", "strategy.signal_total_return"
    params = hypothesis.frozen_params_of(settings, family="momentum")
    assert params[first] is True and params[second] is True
    table = ((first, 1, 99), (second, True, 99))
    monkeypatch.setattr(frozen, "FROZEN_KEY_DEFAULTS", table)
    without_second = registry.params_sha256({k: v for k, v in params.items() if k != second})
    without_both = registry.params_sha256(
        {k: v for k, v in params.items() if k not in (first, second)}
    )
    assert hypothesis.frozen_hash_matches(settings, without_second, family="momentum")
    assert not hypothesis.frozen_hash_matches(settings, without_both, family="momentum")


def test_invalid_frozen_value_names_its_key_and_the_file_value(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """#1093: `Settings` hides input values in its errors, so the refusal re-renders
    the offending frozen key with the file's own value (frozen values are never
    secrets: a file may name frozen keys only)."""
    text = FIXTURE.read_text()
    assert "\ntop_fraction = 0.10\n" in text
    path = _copy(tmp_path, text.replace("\ntop_fraction = 0.10\n", "\ntop_fraction = 7.5\n", 1))
    with pytest.raises(HypothesisFileError) as excinfo:
        _register(conn, path, settings)
    message = str(excinfo.value)
    assert "strategy.top_fraction = 7.5" in message
    assert "less than or equal to 1" in message


def test_invalid_list_element_names_its_index_and_value(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    text = FIXTURE.read_text()
    old = "\nsensitivity_per_side_bps = [0.0, 30.0, 60.0, 100.0]\n"
    assert old in text
    path = _copy(tmp_path, text.replace(old, "\nsensitivity_per_side_bps = [0.0, -30.0]\n", 1))
    with pytest.raises(HypothesisFileError) as excinfo:
        _register(conn, path, settings)
    assert "costs.sensitivity_per_side_bps.1 = -30.0" in str(excinfo.value)


# --- The family registry: unlisted-family failures (ADR 0014, T128) ----------


def test_required_keys_unchanged_for_momentum_and_profitability(settings: Settings) -> None:
    """The derived `required_keys` returns today's sets for both families."""
    momentum_required = hypothesis.required_keys("momentum")
    assert {"holdout.start", "holdout.end"} <= momentum_required
    assert {
        k for k in _spec_frozen_keys() if k.startswith(("strategy.", "costs."))
    } - frozen.POST_REGISTRATION_OWN_KEYS - LATE_COST_KEYS <= momentum_required
    assert not any(k.startswith("profitability.") for k in momentum_required)
    profitability_required = hypothesis.required_keys("profitability")
    assert {"holdout.start", "holdout.end"} <= profitability_required
    assert {
        k for k in _spec_frozen_keys() if k.startswith(("profitability.", "costs."))
    } - LATE_COST_KEYS <= (profitability_required)
    assert not any(k.startswith("strategy.") for k in profitability_required)


def test_required_keys_raises_for_an_unlisted_family() -> None:
    with pytest.raises(KeyError):
        hypothesis.required_keys("nosuch")


def test_frozen_params_of_raises_for_an_unlisted_family(settings: Settings) -> None:
    """The momentum fallback goes (ADR 0014 point 2): an unlisted family raises instead
    of inheriting momentum's identity."""
    with pytest.raises(KeyError):
        hypothesis.frozen_params_of(settings, family="nosuch")


def test_frozen_hash_matches_raises_for_an_unlisted_family(settings: Settings) -> None:
    with pytest.raises(KeyError):
        hypothesis.frozen_hash_matches(settings, "0" * 64, family="nosuch")


def test_parse_file_refuses_a_non_string_family(tmp_path: Path) -> None:
    """`:185`'s non-string default raises (ADR 0014 point 2)."""
    text = FIXTURE.read_text().replace('family = "momentum"', "family = 3", 1)
    with pytest.raises(HypothesisFileError, match="family"):
        hypothesis.parse_file(_copy(tmp_path, text))


# --- registration after the lab (strategy-lab plan T104c) ----------------------

#: The fixture with `in_sample_start` moved so a 12-month formation anchor at the first
#: rebalance falls inside the fixture bars (first session 2017-01-03).
LAB_START = ("in_sample_start = 2017-01-31", "in_sample_start = 2018-01-31")
_LAB_TABLES = ("hypotheses", "hypothesis_fingerprints", "owner_decisions", "family_rules")


def _lab_file(tmp_path: Path, *edits: tuple[str, str], slug: str = SLUG) -> Path:
    """The momentum fixture with `LAB_START` and `edits` applied, as `<slug>.md`."""
    text = FIXTURE.read_text()
    for old, new in (LAB_START, *edits):
        assert old in text, old
        text = text.replace(old, new, 1)
    text = text.replace(f'slug = "{SLUG}"', f'slug = "{slug}"')
    path = tmp_path / "lab" / f"{slug}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


def _counts(conn: duckdb.DuckDBPyConnection) -> dict[str, int]:
    return {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # type: ignore[index]
        for table in _LAB_TABLES
    }


def _direct(
    conn: duckdb.DuckDBPyConnection, path: Path, settings: Settings, *, slug: str | None = None
) -> registry.HypothesisRecord:
    """`path` registered straight through the registry (a pre-lab registration, or a
    sweep's variant with `slug`)."""
    parsed = hypothesis.parse_file(path)
    return registry.register_hypothesis(
        conn,
        slug=slug or parsed.slug,
        family=parsed.family,
        title=parsed.title,
        doc_path=path.as_posix(),
        doc_sha256=parsed.doc_sha256,
        params=hypothesis.frozen_params(parsed, settings),
        in_sample_start=parsed.in_sample_start,
        holdout_start=parsed.holdout_start,
        holdout_end=parsed.holdout_end,
        registered_by="test",
        settings=settings,
    )


def _fingerprint(record: registry.HypothesisRecord) -> str:
    return frozen.fingerprint(record.family, frozen.frozen_values(record), record.in_sample_start)


def _pre_lab_twin(
    conn: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path
) -> registry.HypothesisRecord:
    """H1's fixture twin as the lab migration leaves it: registered, marked pre-lab,
    fingerprinted, and its family rules written from it."""
    record = _direct(conn, _lab_file(tmp_path), settings)
    mark_pre_lab(conn, record.hypothesis_id)
    lab_registry.write_fingerprint(conn, record.hypothesis_id, _fingerprint(record))
    lab_registry.write_family_rules(
        conn,
        family=record.family,
        first_hypothesis_id=record.hypothesis_id,
        parent_family=None,
        holdout_start=record.holdout_start,
        holdout_end=record.holdout_end,
        in_sample_start=record.in_sample_start,
        fixed_params={
            k: v
            for k, v in frozen.frozen_values(record).items()
            if k.startswith(FORBIDDEN_AXIS_PREFIXES)
        },
        sr_star_seed_annual=None,
        settings=settings,
    )
    return record


def _variant(
    conn: duckdb.DuckDBPyConnection, settings: Settings, path: Path
) -> registry.HypothesisRecord:
    """A one-variant sweep registration whose variant has `path`'s frozen set."""
    parsed = hypothesis.parse_file(path)
    sweep_row = lab_registry.register_sweep(
        conn,
        slug=f"{parsed.slug}-sweep",
        family=parsed.family,
        title="one-value sweep",
        doc_path=f"docs/sweeps/{parsed.slug}-sweep.md",
        doc_sha256="s" * 64,
        grid={"strategy.top_fraction": [0.15]},
        n_variants=1,
        selection_statistic="sharpe_annual_excess_spy",
        expected_excess_cagr_spy_pp=0.0,
        expected_range_pp=(-2.0, 2.0),
        promote_at_least=0.5,
        retire_below=0.0,
        in_sample_start=parsed.in_sample_start,
        holdout_start=parsed.holdout_start,
        holdout_end=parsed.holdout_end,
        registered_by="test",
        settings=settings,
    )
    record = _direct(conn, path, settings, slug=f"{parsed.slug}-sweep--r{sweep_row.sweep_id}-v1")
    fingerprint = _fingerprint(record)
    lab_registry.write_sweep_variant(
        conn,
        sweep_id=sweep_row.sweep_id,
        variant_index=1,
        hypothesis_id=record.hypothesis_id,
        fingerprint=fingerprint,
        variant_params={"strategy.top_fraction": 0.15},
    )
    lab_registry.write_fingerprint(conn, record.hypothesis_id, fingerprint)
    return record


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, Any]]]:
    """Every `registry.register_hypothesis` call, recorded and passed through."""
    calls: list[dict[str, Any]] = []
    real = registry.register_hypothesis

    def record(*args: Any, **kwargs: Any) -> registry.HypothesisRecord:
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(registry, "register_hypothesis", record)
    yield calls


def test_without_the_lab_a_new_file_registers_as_in_phase_3(
    fixture_store: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path
) -> None:
    """A plain fixture store (the owner's store before the lab migration): a new
    standalone file, a nudged one and another family's register with no promotion."""
    assert not is_lab_initialised(fixture_store)
    first = _register(fixture_store, _lab_file(tmp_path), settings)
    nudged = _register(
        fixture_store,
        _lab_file(tmp_path, ("top_fraction = 0.10", "top_fraction = 0.15"), slug="nudged"),
        settings,
    )
    assert nudged.hypothesis_id > first.hypothesis_id
    prof = _register(fixture_store, PROF_FIXTURE, settings)
    assert prof.family == "profitability"
    assert fixture_store.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (3,)


def test_without_the_lab_a_pre_lab_stored_set_is_returned_by_its_canonical_set(
    conn: duckdb.DuckDBPyConnection, settings: Settings, recorded: list[dict[str, Any]]
) -> None:
    """H1 registered before `schedule.*` and `gap.stale_listing_sessions` landed: its
    unchanged file returns the stored record (no second row, no registry call)."""
    parsed = hypothesis.parse_file(FIXTURE)
    params = {
        k: v
        for k, v in hypothesis.frozen_params(parsed, settings).items()
        if not k.startswith(("schedule.", "gap.stale_listing_sessions"))
    }
    stored = registry.register_hypothesis(
        conn,
        slug=parsed.slug,
        family=parsed.family,
        title=parsed.title,
        doc_path=FIXTURE.as_posix(),
        doc_sha256=parsed.doc_sha256,
        params=params,
        in_sample_start=parsed.in_sample_start,
        holdout_start=parsed.holdout_start,
        holdout_end=parsed.holdout_end,
        registered_by="test",
        settings=settings,
    )
    recorded.clear()

    again = _register(conn, FIXTURE, settings)

    assert again == stored
    assert recorded == []
    assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (1,)


def test_on_the_lab_h1s_unchanged_file_returns_its_record_and_writes_nothing(
    lab_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    recorded: list[dict[str, Any]],
) -> None:
    twin = _pre_lab_twin(lab_store, settings, tmp_path)
    before = _counts(lab_store)
    recorded.clear()

    again = _register(lab_store, _lab_file(tmp_path), settings)

    assert again == twin
    assert _counts(lab_store) == before
    assert recorded == []


def test_on_the_lab_a_prose_only_edit_is_refused(
    lab_store: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path
) -> None:
    _pre_lab_twin(lab_store, settings, tmp_path)
    path = _lab_file(tmp_path)
    path.write_text(path.read_text() + "\nA prose edit.\n")
    before = _counts(lab_store)

    with pytest.raises(hypothesis.ProseOnlyEditError, match="prose-only"):
        _register(lab_store, path, settings)
    assert _counts(lab_store) == before


def test_on_the_lab_a_nudged_standalone_file_is_refused_naming_the_one_value_sweep(
    lab_store: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path
) -> None:
    _pre_lab_twin(lab_store, settings, tmp_path)
    nudged = _lab_file(tmp_path, ("top_fraction = 0.10", "top_fraction = 0.15"))
    before = _counts(lab_store)

    with pytest.raises(LabRegistrationError, match="one-value sweep"):
        _register(lab_store, nudged, settings)
    assert _counts(lab_store) == before


def test_on_the_lab_a_promoted_file_is_accepted_with_its_promotion_and_refused_without(
    lab_store: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path
) -> None:
    _pre_lab_twin(lab_store, settings, tmp_path)
    promoted = _lab_file(
        tmp_path, ("top_fraction = 0.10", "top_fraction = 0.15"), slug="fixture-promoted"
    )
    variant = _variant(lab_store, settings, promoted)
    before = _counts(lab_store)

    with pytest.raises(LabRegistrationError, match="one-value sweep"):
        _register(lab_store, promoted, settings)
    assert _counts(lab_store) == before

    record = hypothesis.register(
        lab_store,
        promoted,
        registered_by="test",
        settings=settings,
        promotion_of=variant.hypothesis_id,
    )
    assert record.slug == "fixture-promoted"
    assert _fingerprint(record) == _fingerprint(variant)
    # `sweep promote` (T109) appends the decision naming it; re-registering the
    # unchanged file then returns it.
    decision = {
        "decision_id": 1,
        "made_at": utc_now(),
        "kind": "promotion",
        "hypothesis_id": record.hypothesis_id,
        "values_json": "{}",
        "reason": "test",
    }
    lab_store.execute(
        "INSERT INTO owner_decisions (decision_id, made_at, kind, hypothesis_id, values_json, "
        "reason) VALUES ($decision_id, $made_at, $kind, $hypothesis_id, $values_json, $reason)",
        decision,
    )
    assert lab_registry.promotion_for(lab_store, record.hypothesis_id) is not None
    assert _register(lab_store, promoted, settings) == record


def test_on_the_lab_a_promotion_of_a_non_variant_or_another_fingerprint_is_refused(
    lab_store: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path
) -> None:
    twin = _pre_lab_twin(lab_store, settings, tmp_path)
    variant = _variant(
        lab_store,
        settings,
        _lab_file(tmp_path, ("top_fraction = 0.10", "top_fraction = 0.15"), slug="v"),
    )
    other = _lab_file(tmp_path, ("top_fraction = 0.10", "top_fraction = 0.20"), slug="other")
    before = _counts(lab_store)

    for promotion_of, match in (
        (twin.hypothesis_id, "not a sweep variant"),
        (
            variant.hypothesis_id,
            "fingerprint differs",
        ),
    ):
        with pytest.raises(LabRegistrationError, match=match):
            hypothesis.register(
                lab_store, other, registered_by="test", settings=settings, promotion_of=promotion_of
            )
    assert _counts(lab_store) == before


def test_on_the_lab_a_promoted_file_off_the_family_rules_is_refused(
    lab_store: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path
) -> None:
    _pre_lab_twin(lab_store, settings, tmp_path)
    # `gap.count_share_threshold` is outside the fingerprint, inside the family rules.
    off = _lab_file(
        tmp_path,
        ("top_fraction = 0.10", "top_fraction = 0.15"),
        ("count_share_threshold = 0.05", "count_share_threshold = 0.04"),
        slug="off-rules",
    )
    variant = _variant(lab_store, settings, off)
    before = _counts(lab_store)

    with pytest.raises(LabRegistrationError, match=r"gap\.count_share_threshold"):
        hypothesis.register(
            lab_store,
            off,
            registered_by="test",
            settings=settings,
            promotion_of=variant.hypothesis_id,
        )
    assert _counts(lab_store) == before


def test_on_the_lab_a_promoted_file_with_an_infeasible_anchor_is_refused(
    lab_store: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path
) -> None:
    _pre_lab_twin(lab_store, settings, tmp_path)
    # A 24-month formation anchor at the first rebalance (2018-01-31) precedes the
    # fixture's first session (2017-01-03).
    far = _lab_file(tmp_path, ("formation_months = 12", "formation_months = 24"), slug="far")
    variant = _variant(lab_store, settings, far)

    before = _counts(lab_store)

    with pytest.raises(LabRegistrationError, match="precedes the store's first session"):
        hypothesis.register(
            lab_store,
            far,
            registered_by="test",
            settings=settings,
            promotion_of=variant.hypothesis_id,
        )
    assert _counts(lab_store) == before


def test_on_the_lab_a_new_familys_first_standalone_file_is_refused(
    lab_store: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path
) -> None:
    """Family rules are written by `sweep.register` only: a promoted file in a family
    with no rules (here `profitability`, no rules row) is refused."""
    path = tmp_path / "prof" / f"{PROF_SLUG}.md"
    path.parent.mkdir()
    path.write_text(PROF_FIXTURE.read_text())
    variant = _variant(lab_store, settings, path)
    before = _counts(lab_store)

    with pytest.raises(LabRegistrationError, match="no family rules"):
        hypothesis.register(
            lab_store,
            path,
            registered_by="test",
            settings=settings,
            promotion_of=variant.hypothesis_id,
        )
    assert _counts(lab_store) == before


def test_a_file_stored_before_and_after_a_table_key_returns_its_latest_registration(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """The same file registered before `schedule.*` landed (id 1) and after (id 2, a
    new raw hash): the unchanged file returns the latest, not a "not the latest"
    refusal (quant-auditor, #1242)."""
    parsed = hypothesis.parse_file(FIXTURE)
    full = hypothesis.frozen_params(parsed, settings)
    old = {k: v for k, v in full.items() if not k.startswith(("schedule.", "gap.stale_listing"))}
    ids = [
        registry.register_hypothesis(
            conn,
            slug=parsed.slug,
            family=parsed.family,
            title=parsed.title,
            doc_path=FIXTURE.as_posix(),
            doc_sha256=parsed.doc_sha256,
            params=params,
            in_sample_start=parsed.in_sample_start,
            holdout_start=parsed.holdout_start,
            holdout_end=parsed.holdout_end,
            registered_by="test",
            settings=settings,
        ).hypothesis_id
        for params in (old, full)
    ]
    assert ids == [1, 2]

    assert _register(conn, FIXTURE, settings).hypothesis_id == 2


def test_without_the_lab_a_frozen_key_outside_the_fingerprint_is_a_new_hypothesis(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """`gap.count_share_threshold` is frozen but outside the fingerprint: changing it is
    a new frozen set (Phase 3: a new hypothesis), never a prose-only edit."""
    path = _copy(tmp_path)
    first = _register(conn, path, settings)
    path.write_text(
        path.read_text().replace("count_share_threshold = 0.05", "count_share_threshold = 0.04")
    )
    second = _register(conn, path, settings)
    assert second.hypothesis_id > first.hypothesis_id


# --- the turnover key: required-keys carve-out and family refusals (#1358, T165) -----

TURNOVER_KEY = "strategy.turnover_top_fraction"
H1_FILE = Path(__file__).resolve().parents[2] / "docs" / "hypotheses" / "h1-momentum-12-1.md"


def _with_turnover(tmp_path: Path, source: Path, slug: str, value: str) -> Path:
    """`source` with `turnover_top_fraction = <value>` added to its `[strategy]` table."""
    text = source.read_text()
    assert "\n[strategy]\n" in text
    text = text.replace("\n[strategy]\n", f"\n[strategy]\nturnover_top_fraction = {value}\n", 1)
    path = tmp_path / "hypotheses" / f"{slug}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


@pytest.mark.parametrize("family", ["momentum", "oracle", "combined"])
def test_required_keys_leave_out_the_post_registration_key(family: str) -> None:
    assert TURNOVER_KEY in hypothesis.family_frozen_keys(family)  # frozen, not required
    assert TURNOVER_KEY not in hypothesis.required_keys(family)
    assert "strategy.top_fraction" in hypothesis.required_keys(family)


@pytest.mark.parametrize("path", [H1_FILE, FIXTURE])
def test_h1_and_the_twin_parse_unchanged_without_the_key(path: Path) -> None:
    parsed = hypothesis.parse_file(path)
    assert TURNOVER_KEY not in parsed.file_params
    assert hypothesis.required_keys("momentum") <= set(parsed.file_params)


def test_a_file_without_the_key_freezes_the_default_not_the_live_value(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    live = settings.model_copy(
        update={"strategy": settings.strategy.model_copy(update={"turnover_top_fraction": 0.5})}
    )
    assert live.strategy.turnover_top_fraction == 0.5
    record = _register(conn, FIXTURE, live)
    assert record.params[TURNOVER_KEY] == 1.0
    assert hypothesis.load_frozen(conn, SLUG, settings=live).strategy.turnover_top_fraction == 1.0


def test_a_momentum_file_naming_the_key_freezes_its_value(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    record = _register(conn, _with_turnover(tmp_path, FIXTURE, SLUG, "0.20"), settings)
    assert record.params[TURNOVER_KEY] == 0.2


@pytest.mark.parametrize("value", ["0", "1.5"])
def test_a_value_outside_zero_one_is_refused(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings, value: str
) -> None:
    with pytest.raises(HypothesisFileError, match=r"fail validation.*turnover_top_fraction"):
        _register(conn, _with_turnover(tmp_path, FIXTURE, SLUG, value), settings)


@pytest.mark.parametrize(
    ("source", "slug", "family"),
    [(COMBINED_FIXTURE, COMBINED_SLUG, "combined"), (FIXTURE, SLUG, "oracle")],
)
def test_another_family_naming_a_screen_is_refused_naming_the_key(
    tmp_path: Path,
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    source: Path,
    slug: str,
    family: str,
) -> None:
    path = _with_turnover(tmp_path, source, slug, "0.5")
    path.write_text(path.read_text().replace('family = "momentum"', f'family = "{family}"'))
    with pytest.raises(HypothesisFileError, match=f"{TURNOVER_KEY} is a 'momentum' rule"):
        _register(conn, path, settings)
    assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (0,)


def test_a_combined_file_at_the_default_or_without_the_key_stores_the_default(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    live = settings.model_copy(
        update={"strategy": settings.strategy.model_copy(update={"turnover_top_fraction": 0.5})}
    )
    assert _register(conn, COMBINED_FIXTURE, live).params[TURNOVER_KEY] == 1.0
    named = _with_turnover(tmp_path, COMBINED_FIXTURE, COMBINED_SLUG, "1.0")
    assert hypothesis.frozen_params(hypothesis.parse_file(named), live)[TURNOVER_KEY] == 1.0


def test_a_profitability_file_naming_the_key_is_refused_as_inert(tmp_path: Path) -> None:
    text = PROF_FIXTURE.read_text().replace(
        "\n[costs]\n", "\n[strategy]\nturnover_top_fraction = 1.0\n\n[costs]\n", 1
    )
    path = tmp_path / "hypotheses" / f"{PROF_SLUG}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    with pytest.raises(HypothesisFileError, match="another family"):
        hypothesis.parse_file(path)


def test_a_registration_stored_before_the_entry_still_matches_and_is_returned(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """H1's case: stored without the key. `frozen_hash_matches` holds on its loaded
    settings, and `hypothesis register` on the unchanged file writes nothing."""
    parsed = hypothesis.parse_file(FIXTURE)
    # #3076: a registration from before these entries predates the issuer-class key
    # too, so it reads the key's table default `[]` (the live default excludes).
    settings = settings.model_copy(
        update={"universe": settings.universe.model_copy(update={"exclude_issuer_classes": []})}
    )
    later = (
        TURNOVER_KEY,
        "metrics.risk_free_source",
        "metrics.risk_free_series",
        "metrics.risk_free_basis",
        "strategy.hold_sessions",
        "strategy.hold_target_names",
        "strategy.rebalance_band",
        "universe.rank_by",
        "costs.spread_bps",
        "costs.impact_coeff",
        "costs.adv_sessions",
        "strategy.signal_delay_sessions",
        "strategy.placebo",
        "strategy.placebo_seed",
        "master.chains",
        "master.chains_dismissed",
        "master.chain_window_sessions",
        "master.chain_max_price_ratio",
        "adjust.apply_spin_offs",
        "strategy.hold_top_fraction",
        "backtest.delisting_failure_return",
        "universe.shares_split_dating",
        "universe.exclude_issuer_classes",
        "portfolio.side",
        "portfolio.gross_exposure",
        "portfolio.net_exposure",
        "portfolio.short_min_price",
        "portfolio.short_cover_weight",
        "portfolio.max_weight",
        "portfolio.sizing",
        "portfolio.vol_lookback_sessions",
        "costs.borrow_bps_per_year",
        "costs.borrow_sensitivity_bps",
    )
    params = {k: v for k, v in hypothesis.frozen_params(parsed, settings).items() if k not in later}
    record = registry.register_hypothesis(
        conn,
        slug=parsed.slug,
        family=parsed.family,
        title=parsed.title,
        doc_path=FIXTURE.as_posix(),
        doc_sha256=parsed.doc_sha256,
        params=params,
        in_sample_start=parsed.in_sample_start,
        holdout_start=parsed.holdout_start,
        holdout_end=parsed.holdout_end,
        registered_by="test",
        settings=settings,
    )
    live = settings.model_copy(
        update={"strategy": settings.strategy.model_copy(update={"turnover_top_fraction": 0.5})}
    )
    loaded = hypothesis.load_frozen(conn, SLUG, settings=live)
    assert loaded.strategy.turnover_top_fraction == 1.0
    assert hypothesis.frozen_hash_matches(loaded, record.params_sha256, family="momentum")
    assert _register(conn, FIXTURE, live).hypothesis_id == record.hypothesis_id
    assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (1,)


def test_a_screened_registration_runs_at_its_frozen_fraction(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """T165c applies the key (#1358) and T211e applies `adjust.apply_spin_offs` (#1894),
    and T239 applies `strategy.hold_top_fraction` (#657), so `NOT_YET_APPLIED_KEYS` is
    empty and a registration at 0.20 loads at 0.20 (until T165c, quant-auditor on #1387
    had it refused)."""
    # T328c (#2670) applies the delisting policy key, so the set is empty again.
    assert frozenset() == hypothesis.NOT_YET_APPLIED_KEYS
    _register(conn, _with_turnover(tmp_path, FIXTURE, SLUG, "0.20"), settings)
    loaded = hypothesis.load_frozen(conn, SLUG, settings=settings)
    assert loaded.strategy.turnover_top_fraction == 0.20


# --- operations files (paper plan T160b; strategy-lab spec req 1, amendment 2026-10-10) --


@pytest.fixture
def ops(lab_store: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path) -> Any:
    """`test_promotion`'s lab family (H1's twin with rules and a counted trial) and a
    complete two-variant sweep whose argmax is v1; the operations file runs v2."""
    from backtest.test_promotion import Lab

    root = tmp_path / "ops-files"
    root.mkdir()
    built = Lab(lab_store, settings, root)
    built.trial(built.twin(), 0.3)
    sweep, variants = built.sweep([0.15, 0.25])
    for variant, sharpe in zip(variants, (1.5, 0.4), strict=True):
        built.trial(variant, sharpe)
    built.sweep_row, built.variants = sweep, variants  # type: ignore[attr-defined]
    return built


OPS_SLUG = "ops-book"
OPS_REASON = "a machine test for the shakedown, chosen for trading activity"
_OPS_TABLES = ("hypotheses", "hypothesis_fingerprints", "owner_decisions", "trials")


def _ops_counts(conn: duckdb.DuckDBPyConnection) -> dict[str, int]:
    return {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # type: ignore[index]
        for table in _OPS_TABLES
    }


def _ops_register(ops: Any, path: Path, variant_slug: str) -> hypothesis.OperationsBookOutcome:
    from backtest.test_promotion import CODE

    return hypothesis.register_operations_book(
        ops.conn,
        path,
        variant_slug,
        OPS_REASON,
        registered_by="owner",
        settings=ops.settings,
        code_vintage=CODE,
    )


def _ops_refused(ops: Any, path: Path, variant_slug: str, match: str) -> None:
    before = _ops_counts(ops.conn)
    with pytest.raises(LabRegistrationError, match=match):
        _ops_register(ops, path, variant_slug)
    assert _ops_counts(ops.conn) == before


def test_an_operations_file_registers_with_its_decision_and_n_and_v_unchanged(ops: Any) -> None:
    from tradepartner.backtest import results

    sweep, (_v1, v2) = ops.sweep_row, ops.variants
    n_before = results.family_n(ops.conn, "momentum")
    v_before = registry.family_sharpes(ops.conn, "momentum").variance("excess_spy")
    trials_before = _ops_counts(ops.conn)["trials"]

    outcome = _ops_register(ops, ops.file(OPS_SLUG, 0.25), v2.slug)

    record = registry.get_hypothesis(ops.conn, OPS_SLUG)
    assert outcome.registered == record and outcome.variant == v2
    assert _fingerprint(record) == _fingerprint(v2)
    (stored,) = ops.conn.execute(  # type: ignore[misc]
        "SELECT fingerprint FROM hypothesis_fingerprints WHERE hypothesis_id = ?",
        [record.hypothesis_id],
    ).fetchone()
    assert stored == _fingerprint(v2)
    decision = lab_registry.operations_book_for(ops.conn, record.hypothesis_id)
    assert decision is not None and decision.decision_id == outcome.decision_id
    assert decision.reason == OPS_REASON
    assert decision.values["sweep_id"] == sweep.sweep_id
    assert decision.values["variant_hypothesis_id"] == v2.hypothesis_id
    assert decision.values["operations_hypothesis_id"] == record.hypothesis_id
    assert decision.values["variant_index"] == 2
    assert decision.values["sharpe_annual_excess_spy"] == pytest.approx(0.4)
    assert decision.values["family_n"] == n_before
    assert decision.values["variant_trial_current"] is True
    # Not a promotion: no promotion row, so every spend, cap and identity rule reads
    # it as unpromoted; and no trial, so N and V are unchanged.
    assert lab_registry.promotion_for(ops.conn, record.hypothesis_id) is None
    assert results.family_n(ops.conn, "momentum") == n_before
    assert registry.family_sharpes(ops.conn, "momentum").variance("excess_spy") == v_before
    assert _ops_counts(ops.conn)["trials"] == trials_before


def test_an_operations_file_accepts_a_stale_ok_trial_and_records_it(ops: Any) -> None:
    """A variant whose `ok` trial is from an earlier code vintage (stale, still counted
    in N) is accepted: a rerun would only add trials to N. The decision says so."""
    v2 = ops.variants[1]
    outcome = hypothesis.register_operations_book(
        ops.conn,
        ops.file(OPS_SLUG, 0.25),
        v2.slug,
        OPS_REASON,
        registered_by="owner",
        settings=ops.settings,
        code_vintage="d" * 64,
    )
    assert outcome.values["variant_trial_current"] is False
    assert outcome.values["variant_trial_id"] is not None


def test_an_operations_file_of_a_trial_missing_a_metric_is_a_clean_refusal(ops: Any) -> None:
    v2 = ops.variants[1]
    ops.conn.execute(
        "DELETE FROM trial_metrics WHERE metric = 'periods_per_year' AND trial_id IN "
        "(SELECT trial_id FROM trials WHERE hypothesis_id = ?)",
        [v2.hypothesis_id],
    )
    path = ops.file(OPS_SLUG, 0.25)
    before = _ops_counts(ops.conn)
    # Both are the CLI's usage refusals (exit 2), never a traceback.
    with pytest.raises((HypothesisFileError, registry.RegistryError), match="periods_per_year"):
        _ops_register(ops, path, v2.slug)
    assert _ops_counts(ops.conn) == before


def test_an_operations_file_is_refused_without_the_flag(ops: Any) -> None:
    path = ops.file(OPS_SLUG, 0.25)
    before = _ops_counts(ops.conn)
    with pytest.raises(LabRegistrationError, match="operations file"):
        hypothesis.register(ops.conn, path, registered_by="owner", settings=ops.settings)
    assert _ops_counts(ops.conn) == before


def test_an_operations_file_with_a_changed_non_fingerprint_key_is_refused(ops: Any) -> None:
    """`gap.count_share_threshold` is outside the fingerprint: the fingerprint check
    passes and the canonical frozen-set check (`frozen_set_differences`) names it."""
    v2 = ops.variants[1]
    path = ops.file(OPS_SLUG, 0.25)
    text = path.read_text()
    assert "count_share_threshold = 0.05" in text
    path.write_text(text.replace("count_share_threshold = 0.05", "count_share_threshold = 0.04"))
    parsed = hypothesis.parse_file(path)
    params = hypothesis.frozen_params(parsed, ops.settings)
    assert frozen.fingerprint("momentum", params, parsed.in_sample_start) == _fingerprint(v2)
    _ops_refused(ops, path, v2.slug, r"frozen set differs.*gap\.count_share_threshold")


def test_an_operations_file_of_a_variant_with_no_ok_trial_is_refused(ops: Any) -> None:
    _sweep, (v3,) = ops.sweep([0.35], slug="mom-unrun")
    _ops_refused(ops, ops.file(OPS_SLUG, 0.35), v3.slug, "no counted ok trial")


def test_an_operations_file_outside_paper_families_is_refused(
    ops: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hypothesis, "PAPER_FAMILIES", ("profitability",))
    _ops_refused(ops, ops.file(OPS_SLUG, 0.25), ops.variants[1].slug, "PAPER_FAMILIES")


def test_an_operations_file_of_a_forward_holdout_family_is_refused(ops: Any) -> None:
    """ADR 0016 point 4: the family registered before its holdout starts, so the
    holdout is forward; only the promoted hypothesis's paper book may trade it."""
    from backtest.test_promotion import HOLDOUT

    ops.conn.execute(
        "UPDATE hypotheses SET registered_at = ? WHERE family = 'momentum'",
        [datetime(HOLDOUT[0].year, 1, 2, 12, tzinfo=UTC)],
    )
    _ops_refused(ops, ops.file(OPS_SLUG, 0.25), ops.variants[1].slug, "is forward")


def test_an_operations_file_of_a_variant_already_named_is_refused(ops: Any) -> None:
    v1, v2 = ops.variants
    _ops_register(ops, ops.file(OPS_SLUG, 0.25), v2.slug)
    _ops_refused(ops, ops.file("ops-book-2", 0.25), v2.slug, "already named by decision")
    # A promotion row naming v1 refuses v1 too.
    registry.record_decision(
        ops.conn,
        kind="operations_book",
        reason="stand-in",
        values={"variant_hypothesis_id": v1.hypothesis_id},
    )
    ops.conn.execute(
        "UPDATE owner_decisions SET kind = 'promotion' WHERE decision_id = "
        "(SELECT MAX(decision_id) FROM owner_decisions)"
    )
    _ops_refused(ops, ops.file("ops-book-3", 0.15), v1.slug, "already named by decision")


def test_an_operations_file_of_a_non_variant_or_registered_slug_is_refused(ops: Any) -> None:
    v2 = ops.variants[1]
    # h1 is a pre-lab parent since T382 (#3118 item 2); a plain registration is neither
    plain = ops.direct(ops.file("plain", 0.25))
    _ops_refused(ops, ops.file(OPS_SLUG, 0.25), plain.slug, "not a sweep variant")
    _ops_refused(ops, ops.file("h1", 0.25), v2.slug, "already registered")
    with pytest.raises(ValueError, match="reason"):
        hypothesis.register_operations_book(
            ops.conn, ops.file(OPS_SLUG, 0.25), v2.slug, " ", registered_by="owner"
        )


# --- T382: an operations file differing in fill price and base cost (#3118 item 2) ----


def _open_file(ops: Any, slug: str, top_fraction: float, cost: float = 60.0) -> Path:
    """`ops.file` at `execution.fill_price = open` and `cost` bp per side."""
    path = ops.file(slug, top_fraction, cost)
    text = path.read_text()
    marker = "[gap]\ncount_share_threshold = 0.05\n"
    assert marker in text
    path.write_text(text.replace(marker, marker + '\n[execution]\nfill_price = "open"\n', 1))
    return path


_OPEN_KEYS = {
    "costs.per_side_bps": {"parent": 15.0, "file": 60.0},
    "execution.fill_price": {"parent": "close", "file": "open"},
}


def test_an_open_basis_operations_file_of_a_variant_registers_with_its_differences(
    ops: Any,
) -> None:
    from tradepartner.backtest import results

    sweep, v2 = ops.sweep_row, ops.variants[1]
    n_before = results.family_n(ops.conn, "momentum")
    v_before = registry.family_sharpes(ops.conn, "momentum").variance("excess_spy")
    trials_before = _ops_counts(ops.conn)["trials"]

    outcome = _ops_register(ops, _open_file(ops, OPS_SLUG, 0.25), v2.slug)

    record = outcome.registered
    assert frozen.frozen_values(record)["execution.fill_price"] == "open"
    assert outcome.values["sweep_id"] == sweep.sweep_id
    assert outcome.values["variant_index"] == 2
    assert outcome.values["variant_hypothesis_id"] == v2.hypothesis_id
    assert outcome.values["parent_fingerprint"] == _fingerprint(v2)
    assert outcome.values["differing_keys"] == _OPEN_KEYS
    # its own fingerprint, written once, not the variant's
    (stored,) = ops.conn.execute(  # type: ignore[misc]
        "SELECT fingerprint FROM hypothesis_fingerprints WHERE hypothesis_id = ?",
        [record.hypothesis_id],
    ).fetchone()
    assert stored == _fingerprint(record) != _fingerprint(v2)
    assert lab_registry.promotion_for(ops.conn, record.hypothesis_id) is None
    assert results.family_n(ops.conn, "momentum") == n_before
    assert registry.family_sharpes(ops.conn, "momentum").variance("excess_spy") == v_before
    assert _ops_counts(ops.conn)["trials"] == trials_before


def test_an_open_basis_operations_file_of_h1_registers_as_a_pre_lab_parent(ops: Any) -> None:
    from backtest.test_promotion import CODE
    from tradepartner.backtest import results, sweep_report

    h1 = registry.get_hypothesis(ops.conn, "h1")
    (h1_trial,) = ops.conn.execute(  # type: ignore[misc]
        "SELECT trial_id FROM trials WHERE hypothesis_id = ?", [h1.hypothesis_id]
    ).fetchone()
    n_before = results.family_n(ops.conn, "momentum")
    v_before = registry.family_sharpes(ops.conn, "momentum").variance("excess_spy")
    trials_before = _ops_counts(ops.conn)["trials"]
    outcome = _ops_register(ops, _open_file(ops, "h1-open", 0.5), "h1")
    assert _ops_counts(ops.conn)["trials"] == trials_before
    assert registry.family_sharpes(ops.conn, "momentum").variance("excess_spy") == v_before
    values = outcome.values
    assert outcome.variant == h1
    assert (values["sweep_id"], values["sweep_slug"], values["variant_index"]) == (None,) * 3
    assert values["variant_hypothesis_id"] == h1.hypothesis_id
    assert values["variant_slug"] == "h1"
    assert values["variant_trial_id"] == h1_trial
    assert values["variant_trial_current"] is True
    assert values["sharpe_annual_excess_spy"] == pytest.approx(0.3)
    assert values["dsr_excess"] is not None
    assert values["family_n"] == n_before == results.family_n(ops.conn, "momentum")
    assert values["parent_fingerprint"] == _fingerprint(h1)
    assert values["differing_keys"] == _OPEN_KEYS
    status = sweep_report.lab_status(ops.conn, ops.settings, code_vintage=CODE)
    (line,) = status.operations_books
    assert (line.slug, line.sweep_slug, line.variant_index) == ("h1-open", None, None)
    rendered = sweep_report.format_lab_status(status)
    assert "operations book of h1 (pre-lab), not promoted" in rendered


def test_a_pre_lab_parent_without_a_counted_ok_trial_is_refused(ops: Any) -> None:
    ops.conn.execute(
        "UPDATE trial_results SET status = 'failed' WHERE trial_id IN "
        "(SELECT trial_id FROM trials WHERE hypothesis_id = "
        "(SELECT hypothesis_id FROM hypotheses WHERE slug = 'h1'))"
    )
    _ops_refused(ops, _open_file(ops, "h1-open", 0.5), "h1", "no counted ok trial")


@pytest.mark.parametrize(
    ("edit", "named"),
    [
        (("top_fraction = 0.25", "top_fraction = 0.35"), r"strategy\.top_fraction"),
        (("count_share_threshold = 0.05", "count_share_threshold = 0.04"), r"gap\."),
        (("commission_per_order = 0.0", "commission_per_order = 1.0"), r"commission_per_order"),
        (("per_side_bps = 60.0", "per_side_bps = 10.0"), r"costs\.per_side_bps \(lower"),
    ],
)
def test_an_operations_file_differing_in_any_other_key_or_a_lower_cost_is_refused_by_name(
    ops: Any, edit: tuple[str, str], named: str
) -> None:
    path = _open_file(ops, OPS_SLUG, 0.25)
    text = path.read_text()
    assert edit[0] in text
    path.write_text(text.replace(edit[0], edit[1], 1))
    _ops_refused(ops, path, ops.variants[1].slug, named)


def test_the_fill_price_exemption_is_an_operations_files_only(ops: Any) -> None:
    """A promoted file at `open` in a `close` family is still refused, and the family
    rule names `execution.fill_price` for anything but an operations file."""
    path = _open_file(ops, "h-open-promoted", 0.25, cost=15.0)
    parsed = hypothesis.parse_file(path)
    params = hypothesis.frozen_params(parsed, ops.settings)
    rules = lab_registry.family_rules(ops.conn, "momentum")
    assert rules is not None
    assert "execution.fill_price" in hypothesis._rule_differences(parsed, params, rules)
    assert hypothesis._rule_differences(parsed, params, rules, operations=True) == []
    before = _ops_counts(ops.conn)
    with pytest.raises(LabRegistrationError, match="fingerprint differs from variant"):
        hypothesis.register(
            ops.conn,
            path,
            registered_by="owner",
            settings=ops.settings,
            promotion_of=ops.variants[1].hypothesis_id,
        )
    assert _ops_counts(ops.conn) == before


def test_an_open_basis_file_registers_beside_a_no_difference_one_once_per_difference_set(
    ops: Any,
) -> None:
    v2 = ops.variants[1]
    _ops_register(ops, ops.file(OPS_SLUG, 0.25), v2.slug)  # today's operations file
    opened = _ops_register(ops, _open_file(ops, "ops-open", 0.25), v2.slug)
    assert opened.values["differing_keys"] == _OPEN_KEYS
    # the same differences: its fingerprint is the first file's, registered once
    _ops_refused(
        ops, _open_file(ops, "ops-open-2", 0.25), v2.slug, "fingerprint is already registered"
    )
    _ops_refused(ops, ops.file("ops-same-2", 0.25), v2.slug, "already named by decision")
    # a re-measured figure is a new difference set: one more file
    later = _ops_register(ops, _open_file(ops, "ops-open-65", 0.25, cost=65.0), v2.slug)
    assert later.values["differing_keys"]["costs.per_side_bps"] == {"parent": 15.0, "file": 65.0}


def test_an_existing_row_without_differing_keys_reads_as_the_empty_set(ops: Any) -> None:
    """`momentum-daily-shakedown`'s row predates `differing_keys`: it names its parent
    under `variant_hypothesis_id` with no differences."""
    v2 = ops.variants[1]
    registry.record_decision(
        ops.conn,
        kind="operations_book",
        reason="stand-in for the shakedown's row",
        values={"variant_hypothesis_id": v2.hypothesis_id},
    )
    _ops_refused(ops, ops.file(OPS_SLUG, 0.25), v2.slug, "already named by decision")
    outcome = _ops_register(ops, _open_file(ops, "ops-open", 0.25), v2.slug)
    assert outcome.values["variant_hypothesis_id"] == v2.hypothesis_id


def test_a_promoted_parent_still_refuses_a_no_difference_file_but_not_an_open_one(
    ops: Any,
) -> None:
    v1 = ops.variants[0]
    registry.record_decision(
        ops.conn,
        kind="operations_book",
        reason="stand-in",
        values={"variant_hypothesis_id": v1.hypothesis_id},
    )
    ops.conn.execute(
        "UPDATE owner_decisions SET kind = 'promotion' WHERE decision_id = "
        "(SELECT MAX(decision_id) FROM owner_decisions)"
    )
    _ops_refused(ops, ops.file(OPS_SLUG, 0.15), v1.slug, "already named by decision")
    assert (
        _ops_register(ops, _open_file(ops, "ops-open", 0.15), v1.slug).values["differing_keys"]
        == _OPEN_KEYS
    )


def test_the_forward_holdout_refusal_holds_for_an_open_basis_file_of_either_parent(
    ops: Any,
) -> None:
    from backtest.test_promotion import HOLDOUT

    ops.conn.execute(
        "UPDATE hypotheses SET registered_at = ? WHERE family = 'momentum'",
        [datetime(HOLDOUT[0].year, 1, 2, 12, tzinfo=UTC)],
    )
    _ops_refused(ops, _open_file(ops, OPS_SLUG, 0.25), ops.variants[1].slug, "is forward")
    _ops_refused(ops, _open_file(ops, "h1-open", 0.5), "h1", "is forward")


def test_a_parent_that_is_neither_a_variant_nor_pre_lab_is_refused(ops: Any) -> None:
    other = ops.direct(ops.file("not-a-parent", 0.4))
    _ops_refused(
        ops, _open_file(ops, OPS_SLUG, 0.4), other.slug, "not a sweep variant or a pre-lab"
    )


# --- ADR 0006 amendment 2026-10-11 (#1540), property 9: family rules unchanged -----


def _named_settings(settings: Settings) -> Settings:
    """Settings naming the pre-T176 universe, as the registrations on the owner's store."""
    return settings.model_copy(
        update={
            "universe": settings.universe.model_copy(update={"exclude_sic_ranges": ((4900, 4999),)})
        }
    )


def test_load_frozen_returns_a_stored_utility_exclusion_under_the_new_default(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    assert settings.universe.exclude_sic_ranges == ()
    _direct(conn, FIXTURE, _named_settings(settings))
    loaded = hypothesis.load_frozen(conn, SLUG, settings=settings)
    assert loaded.universe.exclude_sic_ranges == ((4900, 4999),)


def test_on_the_lab_the_h1_twins_unchanged_file_is_refused_under_the_new_default(
    lab_store: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path
) -> None:
    """Property 9 (iii): the live default no longer reproduces the stored set, so the
    unchanged file returns no record; the record stands."""
    twin = _pre_lab_twin(lab_store, _named_settings(settings), tmp_path)
    before = _counts(lab_store)

    with pytest.raises(LabRegistrationError):
        _register(lab_store, _lab_file(tmp_path), settings)
    assert _counts(lab_store) == before
    assert _register(lab_store, _lab_file(tmp_path), _named_settings(settings)) == twin


# --- the cost terms: the post-registration `costs.*` carve-out (#1792, T210) ---------

COST_TERMS = {
    "costs.spread_bps": 0.0,
    "costs.impact_coeff": 0.0,
    "costs.adv_sessions": 20,
    "costs.borrow_bps_per_year": 0.0,
    "costs.borrow_sensitivity_bps": [],
}
HYPOTHESES = H1_FILE.parent
B9_FILE = HYPOTHESES / "b9-earnings-reaction-drift.md"
#: The registered files whose family is wired on main, and the fixture twins. B9's
#: `earnings_drift` family is not in `config.FAMILIES` yet, so its file is pinned by
#: text below: it names none of the three keys, so the carve-out covers it when it lands.
REGISTERED_FILES = [
    H1_FILE,
    HYPOTHESES / "b3-gross-profitability.md",
    HYPOTHESES / "b10-short-term-momentum.md",
    FIXTURE,
    PROF_FIXTURE,
    COMBINED_FIXTURE,
]


@pytest.mark.parametrize("family", sorted(config.FAMILIES))
def test_required_keys_leave_out_the_post_registration_cost_keys(family: str) -> None:
    required = hypothesis.required_keys(family)
    assert not set(COST_TERMS) & required
    assert set(COST_TERMS) <= set(hypothesis.family_frozen_keys(family))  # frozen, not required
    assert {
        "costs.per_side_bps",
        "costs.commission_per_share",
        "costs.commission_per_order",
        "costs.sensitivity_per_side_bps",
    } <= required


@pytest.mark.parametrize("path", REGISTERED_FILES, ids=lambda p: p.stem)
def test_registered_files_parse_unchanged_and_freeze_the_term_defaults(path: Path) -> None:
    parsed = hypothesis.parse_file(path)
    assert not set(COST_TERMS) & set(parsed.file_params)
    assert hypothesis.required_keys(parsed.family) <= set(parsed.file_params)
    params = hypothesis.frozen_params(parsed, Settings(_env_file=None))  # type: ignore[call-arg]
    assert {key: params[key] for key in COST_TERMS} == COST_TERMS
    assert frozen.is_default(params["costs.adv_sessions"], 20)  # an int, not 20.0


@pytest.mark.parametrize("path", [*REGISTERED_FILES, B9_FILE], ids=lambda p: p.stem)
def test_no_registered_file_names_a_cost_term(path: Path) -> None:
    """The files stay unchanged: none names the three keys, which is why they must not
    be required (spec amendment #1792, item 1)."""
    text = path.read_text()
    for key in COST_TERMS:
        assert f"\n{key.partition('.')[2]} =" not in text, (path.name, key)


@pytest.mark.parametrize(
    ("env", "value"),
    [("COSTS__SPREAD_BPS", "5"), ("COSTS__IMPACT_COEFF", "0.1"), ("COSTS__ADV_SESSIONS", "60")],
)
def test_a_file_without_the_terms_freezes_the_defaults_not_the_live_env(
    conn: duckdb.DuckDBPyConnection,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env: str,
    value: str,
) -> None:
    """A cost assumption never reaches a registration from `.env` (spec amendment #1792,
    item 1): the live value moves, the stored one is the table default."""
    monkeypatch.setenv(env, value)
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(tmp_path / "no.env"))
    live = Settings()
    key = "costs." + env.removeprefix("COSTS__").lower()
    assert live.model_dump(mode="json")["costs"][key.partition(".")[2]] == pytest.approx(
        float(value)
    )
    record = _register(conn, FIXTURE, live)
    assert record.params[key] == COST_TERMS[key]
    loaded = hypothesis.load_frozen(conn, SLUG, settings=live)
    assert getattr(loaded.costs, key.partition(".")[2]) == COST_TERMS[key]


def test_a_file_naming_a_term_freezes_its_value(
    conn: duckdb.DuckDBPyConnection, settings: Settings, tmp_path: Path
) -> None:
    text = FIXTURE.read_text().replace(
        "per_side_bps = 15.0\n", "per_side_bps = 15.0\nspread_bps = 5.0\nimpact_coeff = 0.1\n", 1
    )
    record = _register(conn, _copy(tmp_path, text), settings)
    assert (record.params["costs.spread_bps"], record.params["costs.impact_coeff"]) == (5.0, 0.1)
    assert record.params["costs.adv_sessions"] == 20


def test_h1s_unchanged_file_registered_before_the_terms_writes_nothing(
    conn: duckdb.DuckDBPyConnection, settings: Settings, recorded: list[dict[str, Any]]
) -> None:
    """H1 stored without the three keys: `hypothesis register` on its unchanged file
    returns that record (the three are a suffix of the table at their defaults; a
    registration from before them also predates T187's later chain keys)."""
    parsed = hypothesis.parse_file(H1_FILE)
    # #3076: a registration from before these entries predates the issuer-class key
    # too, so it reads the key's table default `[]` (the live default excludes).
    settings = settings.model_copy(
        update={"universe": settings.universe.model_copy(update={"exclude_issuer_classes": []})}
    )
    later = {
        *COST_TERMS,
        *(k for k in hypothesis.frozen_keys() if k.startswith("master.chain")),
        *(k for k in hypothesis.frozen_keys() if k.startswith("portfolio.")),
        "adjust.apply_spin_offs",
        "strategy.hold_top_fraction",
        "backtest.delisting_failure_return",
        "universe.shares_split_dating",
        "universe.exclude_issuer_classes",
    }
    params = {k: v for k, v in hypothesis.frozen_params(parsed, settings).items() if k not in later}
    stored = registry.register_hypothesis(
        conn,
        slug=parsed.slug,
        family=parsed.family,
        title=parsed.title,
        doc_path=H1_FILE.as_posix(),
        doc_sha256=parsed.doc_sha256,
        params=params,
        in_sample_start=parsed.in_sample_start,
        holdout_start=parsed.holdout_start,
        holdout_end=parsed.holdout_end,
        registered_by="test",
        settings=settings,
    )
    recorded.clear()

    assert _register(conn, H1_FILE, settings) == stored
    assert recorded == []
    assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (1,)
    loaded = hypothesis.load_frozen(conn, parsed.slug, settings=settings)
    assert hypothesis.frozen_hash_matches(loaded, stored.params_sha256, family="momentum")


def _ruled_twin(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    fixed: dict[str, Any],
) -> registry.HypothesisRecord:
    """`_pre_lab_twin`, its rules stored without the three cost terms (rules written
    before T210) and with `fixed` laid over them."""
    record = _direct(conn, _lab_file(tmp_path), settings)
    mark_pre_lab(conn, record.hypothesis_id)
    lab_registry.write_fingerprint(conn, record.hypothesis_id, _fingerprint(record))
    rules = {
        k: v
        for k, v in frozen.frozen_values(record).items()
        if k.startswith(FORBIDDEN_AXIS_PREFIXES) and k not in COST_TERMS
    }
    lab_registry.write_family_rules(
        conn,
        family=record.family,
        first_hypothesis_id=record.hypothesis_id,
        parent_family=None,
        holdout_start=record.holdout_start,
        holdout_end=record.holdout_end,
        in_sample_start=record.in_sample_start,
        fixed_params={**rules, **fixed},
        sr_star_seed_annual=None,
        settings=settings,
    )
    return record


@pytest.mark.parametrize(
    ("fixed", "line", "refusal"),
    [
        ({}, "spread_bps = 5.0", None),
        ({}, "impact_coeff = 0.1", None),
        ({}, "adv_sessions = 10", r"costs\.adv_sessions \(not fixed by the family rules\)"),
        (
            {"costs.spread_bps": 5.0},
            "spread_bps = 2.0",
            r"costs\.spread_bps \(lower than the family's 5\.0\)",
        ),
        ({"costs.spread_bps": 5.0}, "spread_bps = 8.0", None),
    ],
    ids=[
        "spread-over-old-rules",
        "impact-over-old-rules",
        "adv-over-old-rules",
        "spread-lower",
        "spread-higher",
    ],
)
def test_on_the_lab_a_promoted_file_may_set_a_term_higher_than_the_rules(
    lab_store: duckdb.DuckDBPyConnection,
    settings: Settings,
    tmp_path: Path,
    fixed: dict[str, Any],
    line: str,
    refusal: str | None,
) -> None:
    """`hypothesis._rule_differences` (spec amendment #1792, item 1): the rules' value of
    a term they lack is its table default, and `spread_bps` and `impact_coeff` may be
    higher than the rules', as `per_side_bps` may; `adv_sessions` may not differ."""
    _ruled_twin(lab_store, settings, tmp_path, fixed)
    promoted = _lab_file(
        tmp_path,
        ("top_fraction = 0.10", "top_fraction = 0.15"),
        ("per_side_bps = 15.0\n", f"per_side_bps = 15.0\n{line}\n"),
        slug="fixture-promoted",
    )
    variant = _variant(lab_store, settings, promoted)
    before = _counts(lab_store)

    def promote() -> registry.HypothesisRecord:
        return hypothesis.register(
            lab_store,
            promoted,
            registered_by="test",
            settings=settings,
            promotion_of=variant.hypothesis_id,
        )

    if refusal is None:
        record = promote()
        assert _fingerprint(record) == _fingerprint(variant)
    else:
        with pytest.raises(LabRegistrationError, match=refusal):
            promote()
        assert _counts(lab_store) == before


# --- T217b: the placebo refusal of an operations file ---------------------------------

_PLACEBO_LINES = '\nplacebo = "shuffle"\nplacebo_seed = 7'


def test_an_operations_file_of_a_placebo_variant_is_refused_with_nothing_written(
    ops: Any,
) -> None:
    """`refused_placebo`: the file's frozen `strategy.placebo` is not `none`, so a fake
    signal is never given a paper book; its variant (a placebo sweep's) is otherwise
    eligible, with a counted ok trial."""
    _sweep, (variant,) = ops.sweep([0.35], slug="mom-placebo", shock=_PLACEBO_LINES)
    ops.trial(variant, 1.0)
    path = ops.file(OPS_SLUG, 0.35, shock=_PLACEBO_LINES)
    _ops_refused(ops, path, variant.slug, rf"{re.escape(str(path))}: refused_placebo")


def test_an_operations_file_of_a_delayed_variant_registers(ops: Any) -> None:
    """A stale-signal strategy is implementable; the paper planner honours the delay."""
    delay = "\nsignal_delay_sessions = 1"
    _sweep, (variant,) = ops.sweep([0.35], slug="mom-delay", shock=delay)
    ops.trial(variant, 1.0)

    outcome = _ops_register(ops, ops.file(OPS_SLUG, 0.35, shock=delay), variant.slug)

    assert frozen.frozen_values(outcome.registered)["strategy.signal_delay_sessions"] == 1


def test_a_standalone_placebo_file_registers(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """How a rung-5 run gets its `trials` row: only the operations road refuses it."""
    text = FIXTURE.read_text()
    assert "\n[strategy]\n" in text
    path = tmp_path / "hypotheses" / "placebo.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        text.replace("\n[strategy]\n", f"\n[strategy]{_PLACEBO_LINES}\n", 1).replace(
            f'slug = "{SLUG}"', 'slug = "placebo"', 1
        )
    )
    record = _register(conn, path, settings)
    assert frozen.frozen_values(record)["strategy.placebo"] == "shuffle"


# --- T211c: the opt-in `adjust.apply_spin_offs` key (#1917) ---------------------------

SPIN_OFFS_KEY = "adjust.apply_spin_offs"


def _spin_offs_file(tmp_path: Path, slug: str, value: str) -> Path:
    """The momentum fixture with `adjust.apply_spin_offs = <value>` in its `[adjust]`."""
    text = FIXTURE.read_text()
    assert "\n[adjust]\n" not in text
    path = tmp_path / "hypotheses" / f"{slug}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        text.replace("\n```\n", f"\n[adjust]\napply_spin_offs = {value}\n```\n", 1).replace(
            f'slug = "{SLUG}"', f'slug = "{slug}"', 1
        )
    )
    return path


def test_apply_spin_offs_is_post_registration_and_applied() -> None:
    """The key is a post-registration member (spec amendment #1894, item 3): not
    required of a file, and no longer in `NOT_YET_APPLIED_KEYS` once T211e applies it."""
    assert SPIN_OFFS_KEY not in hypothesis.NOT_YET_APPLIED_KEYS
    assert SPIN_OFFS_KEY in frozen.POST_REGISTRATION_ADJUST_KEYS
    for family in sorted(config.FAMILIES):
        required = hypothesis.required_keys(family)
        assert SPIN_OFFS_KEY not in required
        assert SPIN_OFFS_KEY in hypothesis.family_frozen_keys(family)  # frozen, not required


def test_a_file_without_the_key_freezes_false_whatever_env_says(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A post-registration key never reaches a registration from `.env` (spec amendment
    #1894, item 3): the live value moves, the stored one is the table default."""
    monkeypatch.setenv("ADJUST__APPLY_SPIN_OFFS", "true")
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(tmp_path / "no.env"))
    live = Settings()
    assert live.adjust.apply_spin_offs is True
    params = hypothesis.frozen_params(hypothesis.parse_file(FIXTURE), live)
    assert params[SPIN_OFFS_KEY] is False


def test_a_file_naming_the_key_freezes_its_value(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    record = _register(conn, _spin_offs_file(tmp_path, SLUG, "true"), settings)
    assert record.params[SPIN_OFFS_KEY] is True


def test_load_frozen_accepts_true_once_t211e_applies_it(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """T211e wires the key, so `load_frozen` yields a `true` registration (spec amendment
    #1894, item 3), where T211c refused it."""
    _register(conn, _spin_offs_file(tmp_path, SLUG, "true"), settings)
    loaded = hypothesis.load_frozen(conn, SLUG, settings=settings)
    assert loaded.adjust.apply_spin_offs is True


def test_load_frozen_accepts_false(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    _register(conn, _spin_offs_file(tmp_path, SLUG, "false"), settings)
    loaded = hypothesis.load_frozen(conn, SLUG, settings=settings)
    assert loaded.adjust.apply_spin_offs is False


# --- T238: the `momentum` buy/hold buffer key (backtest spec amendment #657) ------------

BUFFER_KEY = "strategy.hold_top_fraction"


def _with_buffer(tmp_path: Path, source: Path, slug: str, value: str) -> Path:
    """`source` with `hold_top_fraction = <value>` added to its `[strategy]` table."""
    text = source.read_text()
    assert "\n[strategy]\n" in text
    path = tmp_path / "hypotheses" / f"{slug}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        text.replace("\n[strategy]\n", f"\n[strategy]\nhold_top_fraction = {value}\n", 1)
    )
    return path


def test_the_buffer_key_is_family_only_and_post_registration() -> None:
    assert hypothesis.FAMILY_ONLY_KEYS[BUFFER_KEY] == "momentum"
    assert BUFFER_KEY not in hypothesis.NOT_YET_APPLIED_KEYS  # T239 applies it
    assert BUFFER_KEY in frozen.POST_REGISTRATION_OWN_KEYS
    for family in ("momentum", "oracle", "combined"):
        assert BUFFER_KEY in hypothesis.family_frozen_keys(family)  # frozen, not required
        assert BUFFER_KEY not in hypothesis.required_keys(family)


@pytest.mark.parametrize(
    ("source", "slug", "family"),
    [(COMBINED_FIXTURE, COMBINED_SLUG, "combined"), (FIXTURE, SLUG, "oracle")],
)
def test_another_family_naming_the_buffer_is_refused_naming_the_key(
    tmp_path: Path,
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    source: Path,
    slug: str,
    family: str,
) -> None:
    path = _with_buffer(tmp_path, source, slug, "0.20")
    path.write_text(path.read_text().replace('family = "momentum"', f'family = "{family}"'))
    with pytest.raises(HypothesisFileError, match=f"{BUFFER_KEY} is a 'momentum' rule"):
        _register(conn, path, settings)
    assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone() == (0,)


def test_a_file_without_the_buffer_freezes_zero_not_the_live_value(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    live = settings.model_copy(
        update={"strategy": settings.strategy.model_copy(update={"hold_top_fraction": 0.3})}
    )
    assert _register(conn, FIXTURE, live).params[BUFFER_KEY] == 0.0
    assert hypothesis.load_frozen(conn, SLUG, settings=live).strategy.hold_top_fraction == 0.0


def test_a_value_equal_to_top_fraction_registers_as_the_default(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    record = _register(conn, _with_buffer(tmp_path, FIXTURE, SLUG, "0.10"), settings)
    assert record.params[BUFFER_KEY] == 0.0


def test_a_value_between_zero_and_top_fraction_is_refused(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    with pytest.raises(HypothesisFileError, match=r"fail validation.*hold_top_fraction"):
        _register(conn, _with_buffer(tmp_path, FIXTURE, SLUG, "0.05"), settings)


def test_load_frozen_loads_a_buffered_registration_after_t239(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """T239 applies the key, so a `momentum` registration at 0.20 loads at 0.20: the run
    records results under a buffer the engine reads (before T239 this was refused)."""
    record = _register(conn, _with_buffer(tmp_path, FIXTURE, SLUG, "0.20"), settings)
    assert record.params[BUFFER_KEY] == 0.2
    assert hypothesis.load_frozen(conn, SLUG, settings=settings).strategy.hold_top_fraction == 0.2


# --- the `portfolio` section (T219; backtest spec amendment #1872, item 1) ------------


def test_portfolio_keys_are_allowed_and_frozen_at_their_defaults(
    tmp_path: Path, settings: Settings
) -> None:
    """A file may name the five keys (`frozen_keys` includes the section), and absent
    they freeze at their table defaults: a file naming `side` at its default is the same
    registration as one that omits it (`frozen_params`' `fixed` map reads the table,
    not live `Settings`)."""
    text = FIXTURE.read_text().replace("\n```\n", '\n[portfolio]\nside = "long_only"\n```\n', 1)
    parsed = hypothesis.parse_file(_copy(tmp_path, text))
    explicit = hypothesis.frozen_params(parsed, settings)
    twin = hypothesis.frozen_params(hypothesis.parse_file(FIXTURE), settings)
    assert explicit == twin
    assert explicit["portfolio.side"] == "long_only"
    assert explicit["portfolio.short_min_price"] == 5.0
    table = {key: default for key, default, _version in frozen.FROZEN_KEY_DEFAULTS}
    for key in frozen.POST_REGISTRATION_PORTFOLIO_KEYS:
        assert explicit[key] == table[key], key


def test_a_long_short_file_freezes_its_portfolio_values(tmp_path: Path, settings: Settings) -> None:
    """The file's signed settings survive the normal parse and freeze path."""
    parsed = hypothesis.parse_file(_long_short_file(tmp_path))
    params = hypothesis.frozen_params(parsed, settings)
    assert params["portfolio.side"] == "long_short"
    assert params["portfolio.net_exposure"] == 0.0
    assert params["costs.borrow_bps_per_year"] == 30.0
    assert params["costs.borrow_sensitivity_bps"] == [0.0, 300.0]


# --- the long/short refusals (T221; backtest spec amendment #1872, items 1 and 6) -----


def _long_short_file(
    tmp_path: Path,
    *,
    headline: float = 30.0,
    sensitivity: list[float] | None = None,
    weighting: str = "equal",
    band: float = 0.0,
    buffer: float = 0.0,
    risk_free_source: str = "store",
) -> Path:
    """Write a signed variant of the fixture through the normal file parser."""
    rates = [0.0, 300.0] if sensitivity is None else sensitivity
    text = FIXTURE.read_text()
    text = text.replace('weighting = "equal"', f"weighting = {json.dumps(weighting)}", 1)
    text = text.replace(
        "signal_total_return = true",
        f"signal_total_return = true\nrebalance_band = {band}\nhold_top_fraction = {buffer}",
        1,
    )
    text = text.replace(
        "per_side_bps = 15.0",
        f"per_side_bps = 15.0\nborrow_bps_per_year = {headline}"
        f"\nborrow_sensitivity_bps = {json.dumps(rates)}",
        1,
    )
    text = text.replace(
        "\n```\n",
        f'\n[portfolio]\nside = "long_short"\nnet_exposure = 0.0\n'
        f"\n[metrics]\nrisk_free_source = {json.dumps(risk_free_source)}\n```\n",
        1,
    )
    return _copy(tmp_path, text)


def _hypotheses(conn: duckdb.DuckDBPyConnection) -> int:
    return int(conn.execute("SELECT count(*) FROM hypotheses").fetchone()[0])  # type: ignore[index]


def test_a_valid_5050_file_registers(
    tmp_path: Path,
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
) -> None:
    record = _register(conn, _long_short_file(tmp_path), settings)
    assert record.params["portfolio.side"] == "long_short"
    assert record.params["costs.borrow_bps_per_year"] == 30.0
    assert record.params["costs.borrow_sensitivity_bps"] == [0.0, 300.0]
    assert _hypotheses(conn) == 1


@pytest.mark.parametrize(
    ("headline", "sensitivity"),
    [(30.0, [0.0, 300.0]), (300.0, [0.0, 30.0]), (100.0, [0.0, 30.0, 300.0]), (30.0, [300.0, 0])],
)
def test_every_headline_with_the_grid_covered_registers(
    tmp_path: Path,
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    headline: float,
    sensitivity: list[float],
) -> None:
    _register(
        conn, _long_short_file(tmp_path, headline=headline, sensitivity=sensitivity), settings
    )
    assert _hypotheses(conn) == 1


@pytest.mark.parametrize(
    ("headline", "sensitivity"),
    [
        (0.0, [0.0, 30.0, 300.0]),  # a 0 bp headline is a reference line only
        (30.0, [0.0]),  # 300 bp missing
        (30.0, [300.0]),  # 0 bp missing
        (300.0, [0.0]),  # 30 bp missing
        (30.0, []),
        (100.0, [0.0, 30.0]),
    ],
)
def test_a_missing_borrow_line_is_refused_by_name_before_any_write(
    tmp_path: Path,
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    headline: float,
    sensitivity: list[float],
) -> None:
    path = _long_short_file(tmp_path, headline=headline, sensitivity=sensitivity)
    with pytest.raises(HypothesisFileError, match=rf"^{re.escape(str(path))}: refused_borrow_rate"):
        _register(conn, path, settings)
    assert _hypotheses(conn) == 0


@pytest.mark.parametrize(
    "override",
    [
        {"strategy__weighting": "hold"},
        {"strategy__rebalance_band": 0.02},
        {"strategy__hold_top_fraction": 0.2},
    ],
)
def test_a_hold_a_band_or_a_buffer_on_a_signed_book_is_refused_by_name_before_any_write(
    tmp_path: Path,
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    override: dict[str, Any],
) -> None:
    names = {
        "strategy__weighting": "weighting",
        "strategy__rebalance_band": "band",
        "strategy__hold_top_fraction": "buffer",
    }
    changed = {names[key]: value for key, value in override.items()}
    path = _long_short_file(tmp_path, **changed)
    with pytest.raises(HypothesisFileError, match=rf"^{re.escape(str(path))}: refused_portfolio"):
        _register(conn, path, settings)
    assert _hypotheses(conn) == 0


def test_refused_portfolio_comes_before_refused_borrow_rate(
    tmp_path: Path,
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
) -> None:
    path = _long_short_file(tmp_path, band=0.02, headline=0.0)
    with pytest.raises(HypothesisFileError, match="refused_portfolio"):
        _register(conn, path, settings)


def test_a_long_only_file_takes_no_new_branch(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """Hold, a band, a buffer and a 0 bp borrow headline are no concern of a long-only
    book's registration (the refusals read `portfolio.side` first)."""
    for params in (
        {},
        {"strategy.weighting": "hold", "strategy.rebalance_band": 0.02},
        {"strategy.hold_top_fraction": 0.2, "costs.borrow_bps_per_year": 0.0},
        {"portfolio.side": "long_only", "costs.borrow_sensitivity_bps": []},
    ):
        assert hypothesis.long_short_refusal(params) is None
    _register(conn, _copy(tmp_path), settings)
    assert _hypotheses(conn) == 1


def test_long_short_refused_when_risk_free_source_is_constant(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """A long_short file with metrics.risk_free_source = "constant" is refused."""
    params = {
        "portfolio.side": "long_short",
        "strategy.weighting": "equal",
        "strategy.rebalance_band": 0.0,
        "strategy.hold_top_fraction": 0.0,
        "costs.borrow_bps_per_year": 30.0,
        "costs.borrow_sensitivity_bps": [0.0, 300.0],
        "metrics.risk_free_source": "constant",
    }
    refusal = hypothesis.long_short_refusal(params)
    assert refusal is not None
    assert refusal.startswith("refused_risk_free:")
    path = _long_short_file(tmp_path, risk_free_source="constant")
    with pytest.raises(HypothesisFileError, match=r"^.*: refused_risk_free:"):
        _register(conn, path, settings)
    assert _hypotheses(conn) == 0


def test_long_short_with_store_risk_free_source_passes(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """A long_short file with metrics.risk_free_source = "store" and otherwise valid
    params passes (copy of existing passing case with the key added)."""
    params = {
        "portfolio.side": "long_short",
        "strategy.weighting": "equal",
        "strategy.rebalance_band": 0.0,
        "strategy.hold_top_fraction": 0.0,
        "costs.borrow_bps_per_year": 30.0,
        "costs.borrow_sensitivity_bps": [0.0, 300.0],
        "metrics.risk_free_source": "store",
    }
    assert hypothesis.long_short_refusal(params) is None
    _register(conn, _long_short_file(tmp_path), settings)
    assert _hypotheses(conn) == 1


def test_long_only_with_constant_risk_free_source_passes(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    """A long_only file with metrics.risk_free_source = "constant" takes no branch."""
    params = {
        "portfolio.side": "long_only",
        "metrics.risk_free_source": "constant",
    }
    assert hypothesis.long_short_refusal(params) is None
    _register(conn, _copy(tmp_path), settings)
    assert _hypotheses(conn) == 1


def test_borrow_keys_are_frozen_at_their_defaults_when_a_file_omits_them(
    settings: Settings,
) -> None:
    params = hypothesis.frozen_params(hypothesis.parse_file(FIXTURE), settings)
    assert params["costs.borrow_bps_per_year"] == 0.0
    assert params["costs.borrow_sensitivity_bps"] == []
    required = hypothesis.required_keys("momentum")
    assert not {"costs.borrow_bps_per_year", "costs.borrow_sensitivity_bps"} & required


def test_a_file_may_name_the_borrow_keys(tmp_path: Path, settings: Settings) -> None:
    text = FIXTURE.read_text().replace(
        "per_side_bps = 15.0",
        "per_side_bps = 15.0\nborrow_bps_per_year = 30.0\nborrow_sensitivity_bps = [0.0, 300.0]",
        1,
    )
    params = hypothesis.frozen_params(hypothesis.parse_file(_copy(tmp_path, text)), settings)
    assert params["costs.borrow_bps_per_year"] == 30.0
    assert params["costs.borrow_sensitivity_bps"] == [0.0, 300.0]


# --- T328a: the delisting failure-return policy (data-foundation amendment #2670) ------

DELISTING_POLICY_KEY = "backtest.delisting_failure_return"


def _delisting_policy_file(tmp_path: Path, slug: str, value: str) -> Path:
    """The momentum fixture with `delisting_failure_return = <value>` in a `[backtest]`."""
    text = FIXTURE.read_text()
    assert "\n[backtest]\n" not in text
    path = tmp_path / "hypotheses" / f"{slug}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        text.replace(
            "\n```\n", f'\n[backtest]\ndelisting_failure_return = "{value}"\n```\n', 1
        ).replace(f'slug = "{SLUG}"', f'slug = "{slug}"', 1)
    )
    return path


def test_the_delisting_policy_is_post_registration_and_applied() -> None:
    assert DELISTING_POLICY_KEY in frozen.POST_REGISTRATION_BACKTEST_KEYS
    # T328c: the engine applies the policy, so it left `NOT_YET_APPLIED_KEYS`.
    assert DELISTING_POLICY_KEY not in hypothesis.NOT_YET_APPLIED_KEYS
    assert DELISTING_POLICY_KEY not in hypothesis.required_keys("momentum")


@pytest.mark.parametrize("value", ["failure_v1", "severe_v1"])
def test_a_nonzero_policy_registers_and_loads_at_its_frozen_value(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings, value: str
) -> None:
    """Refused by `load_frozen` until T328c wired the engine; now it runs at its value."""
    record = _register(conn, _delisting_policy_file(tmp_path, SLUG, value), settings)
    assert record.params[DELISTING_POLICY_KEY] == value
    loaded = hypothesis.load_frozen(conn, SLUG, settings=settings)
    assert loaded.backtest.delisting_failure_return == value


def test_the_none_policy_loads_as_the_last_close_exit(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    _register(conn, _delisting_policy_file(tmp_path, SLUG, "none"), settings)
    loaded = hypothesis.load_frozen(conn, SLUG, settings=settings)
    assert loaded.backtest.delisting_failure_return == "none"
    assert loaded.backtest.delisting_exit == "last_close"


def test_a_short_book_with_a_nonzero_policy_is_refused_by_name() -> None:
    """Short delisting P&L stays closed until ADR 0024 consequence 5 (#2670)."""
    params = {
        "portfolio.side": "long_short",
        "strategy.weighting": "equal",
        "costs.borrow_bps_per_year": 30.0,
        "costs.borrow_sensitivity_bps": [0.0, 300.0],
        "metrics.risk_free_source": "store",
    }
    assert hypothesis.long_short_refusal({**params, DELISTING_POLICY_KEY: "none"}) is None
    for value in ("failure_v1", "severe_v1"):
        refusal = hypothesis.long_short_refusal({**params, DELISTING_POLICY_KEY: value})
        assert refusal is not None
        assert refusal.startswith("refused_delisting_short:")
    long_only = {"portfolio.side": "long_only", DELISTING_POLICY_KEY: "severe_v1"}
    assert hypothesis.long_short_refusal(long_only) is None


def test_a_short_file_with_a_nonzero_policy_is_refused_before_any_write(
    tmp_path: Path, conn: duckdb.DuckDBPyConnection, settings: Settings
) -> None:
    path = _long_short_file(tmp_path)
    path.write_text(
        path.read_text().replace(
            "\n```\n", '\n[backtest]\ndelisting_failure_return = "failure_v1"\n```\n', 1
        )
    )
    with pytest.raises(HypothesisFileError, match="refused_delisting_short"):
        _register(conn, path, settings)
    assert _hypotheses(conn) == 0
