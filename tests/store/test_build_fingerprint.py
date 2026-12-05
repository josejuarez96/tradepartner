"""Pins for the incremental EDGAR rule fingerprint."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest

from tradepartner.adapters import edgar_source
from tradepartner.config import Settings
from tradepartner.config_data import EventsConfig
from tradepartner.config_edgar import PRE_2826_STATEMENT_FACTS, EdgarConfig, MasterConfig
from tradepartner.store import build_fingerprint as module
from tradepartner.store import schema


def _changed(settings: Settings, key: str) -> Settings:
    parts = key.split(".")
    parent: Any = settings if len(parts) == 1 else getattr(settings, parts[0])
    old = getattr(parent, parts[-1])
    if isinstance(old, bool):
        new = not old
    elif isinstance(old, list):
        new = [*old, "TEST"]
    elif isinstance(old, dict):
        new = {**old, "TEST": "TEST"}
    elif isinstance(old, date):
        new = old + timedelta(days=1)
    elif isinstance(old, str):
        new = old + "-test"
    elif old is None:
        new = 1994
    else:
        new = old + 1
    if len(parts) == 1:
        return settings.model_copy(update={key: new})
    return settings.model_copy(update={parts[0]: parent.model_copy(update={parts[1]: new})})


@pytest.mark.parametrize("key", module.HASHED_SETTINGS_KEYS)
def test_every_listed_setting_changes_hash(key: str) -> None:
    settings = Settings(_env_file=None)
    assert (
        module.build_fingerprint(_changed(settings, key)).hash
        != module.build_fingerprint(settings).hash
    )


# Pinned from main (before #2826 added `edgar.statement_fact_units`), then
# re-pinned for #2929's `BUILD_RULES_VERSION` 3, then #2941's 4, then T198's
# flip of `edgar.cover_split_contexts` and `edgar.class_member_link` with
# `FSN_VERSION` and `COVER_VERSION` 7, then #2490's `CURRENT_SCHEMA_VERSION` 47
# (`resume_invocations.book_id`; at 46 the hash is still da136ce7...785df1), then
# #3012's move of the two Form 4 routing keys out of the hash (before T324 seeds
# the real store), then #3056's `BUILD_RULES_VERSION` 5, then #3084's
# `BUILD_RULES_VERSION` 6 with `DELISTING_HTML_VERSION` in the cache names, then
# #3076's `BUILD_RULES_VERSION` 7 and `CURRENT_SCHEMA_VERSION` 48 (`classifications.issuer_class`),
# then #3106's Form 25 cap (hashed setting only; no rules or cache version bump),
# then #3190's `BUILD_RULES_VERSION` 8 (at 7 the hash is d55d7410...dec8145), then
# T389's `CURRENT_SCHEMA_VERSION` 49 (`retracted_rows`; at 48 the hash is 5c00edf7...e07e1b),
# then #3363's `BUILD_RULES_VERSION` 9 (at 8 the hash is 9e881b83...f56932).
# then #3362's `BUILD_RULES_VERSION` 10 (at 9 the hash is 0512a8aa...996a855).
# then #3390's `BUILD_RULES_VERSION` 11 (at 10 the hash is c5591bf7...12cfe).
# then #3325's `BUILD_RULES_VERSION` 12 (at 11 the hash is 0b36a3c6...b69452).
# then #3792's added statement names and the default EPS units (at 12 with the eight
# names the hash is 12d62e30...bb4437; a store seeded then backfills additively),
# then #3808's two debt balance names (before them the hash is c7555f68...edaa99).
PRE_3792_DEFAULT_HASH = "12d62e301d2eb3b01b74e30e447c6fd3d85d381a47a0939a61865f0b82bb4437"
MAIN_DEFAULT_HASH = "d845bdde25b007919e9887d0f5eb03e4068a1b41e02a790865bdbb4cba456972"


def test_hash_at_defaults_equals_the_hex_pinned_from_main() -> None:
    assert module.build_fingerprint(Settings(_env_file=None)).hash == MAIN_DEFAULT_HASH


def test_form25_html_cap_is_hashed() -> None:
    settings = Settings(_env_file=None)
    assert "edgar.form25_html_max_bytes" in module.HASHED_SETTINGS_KEYS
    changed = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"form25_html_max_bytes": 1_000_000})}
    )
    assert module.build_fingerprint(changed).hash != module.build_fingerprint(settings).hash


def test_statement_fact_units_is_classified_and_hashed_only_when_non_empty() -> None:
    settings = Settings(_env_file=None)
    assert "edgar.statement_fact_units" in module.HASHED_SETTINGS_KEYS
    assert module.build_fingerprint(_pre_2826()).hash == PRE_3792_DEFAULT_HASH
    edgar = settings.edgar.model_copy(update={"statement_fact_units": {"revenue": ["EUR"]}})
    assert module.build_fingerprint(settings.model_copy(update={"edgar": edgar})).hash != (
        MAIN_DEFAULT_HASH
    )


@pytest.mark.parametrize("name", module.CACHE_VERSION_NAMES)
def test_each_cache_version_changes_hash(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    settings = Settings(_env_file=None)
    original = module.build_fingerprint(settings).hash
    monkeypatch.setattr(edgar_source, name, getattr(edgar_source, name) + 1)
    assert module.build_fingerprint(settings).hash != original


def test_build_rules_and_edgar_schema_versions_change_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(_env_file=None)
    original = module.build_fingerprint(settings).hash
    monkeypatch.setattr(module, "BUILD_RULES_VERSION", module.BUILD_RULES_VERSION + 1)
    assert module.build_fingerprint(settings).hash != original
    monkeypatch.undo()
    monkeypatch.setattr(module, "EDGAR_SCHEMA_VERSION", module.EDGAR_SCHEMA_VERSION + 1)
    assert module.build_fingerprint(settings).hash != original


def test_bumping_the_store_schema_version_alone_leaves_the_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4029: a migration to a non-EDGAR table must not force a reseed."""
    settings = Settings(_env_file=None)
    original = module.build_fingerprint(settings).hash
    monkeypatch.setattr(schema, "CURRENT_SCHEMA_VERSION", schema.CURRENT_SCHEMA_VERSION + 1)
    assert module.build_fingerprint(settings).hash == original


def test_edgar_schema_version_is_the_seeded_49() -> None:
    assert module.EDGAR_SCHEMA_VERSION == 49


@pytest.mark.parametrize(
    "key",
    (
        "edgar.requests_per_second",
        "edgar.request_timeout_seconds",
        "edgar.retry_backoff_seconds",
        "edgar.cache_dir",
        "edgar.stamp_header_bytes",
        "edgar.incremental_index",
        "edgar.statement_backfill_chunk_ciks",
        "master.chains",
        "master.chains_dismissed",
        "master.keep_successors",
        "edgar.class_member_overrides",
        "edgar.filename_listings_refused",
    ),
)
def test_transport_new_and_per_name_keys_do_not_change_hash(key: str) -> None:
    settings = Settings(_env_file=None)
    if key == "edgar.incremental_index":
        changed = settings.model_copy(
            update={"edgar": settings.edgar.model_copy(update={"incremental_index": True})}
        )
    else:
        changed = _changed(settings, key)
    before = module.build_fingerprint(settings)
    after = module.build_fingerprint(changed)
    assert after.hash == before.hash
    if key in module.PER_NAME_KEYS:
        assert after.per_name[key] != before.per_name[key]


def test_every_master_and_edgar_key_is_classified() -> None:
    classified = (
        set(module.HASHED_SETTINGS_KEYS)
        | set(module.PER_NAME_KEYS)
        | set(module.EXCLUDED_SETTINGS_KEYS)
    )
    actual = {f"master.{key}" for key in MasterConfig.model_fields} | {
        f"edgar.{key}" for key in EdgarConfig.model_fields
    }
    assert actual <= classified
    assert "calendar.start" in classified
    assert "calendar.end" in classified
    assert "benchmarks" in classified
    assert "events.sec_forms" in classified
    assert classified - actual == {
        "benchmarks",
        "calendar.start",
        "calendar.end",
        "events.sec_forms",
        "events.sec_forms_enabled",
        "events.sec_forms_backfill_start",
        "events.form4_xml_price_below",
        "events.form4_zero_price_xml_codes",
        "events.form4_multi_owner_xml",
        "events.form4_compare_trusted",
        "events.form4_compare_decimals",
        "events.form4_compare_tolerance",
        "events.form4_compare_threshold",
    }


@pytest.mark.parametrize(
    "update",
    (
        {"form4_compare_threshold": Decimal("0.5"), "form4_multi_owner_xml": False},
        {"form4_xml_price_below": Decimal("2.00")},
        {"form4_zero_price_xml_codes": ["TEST"]},
    ),
)
def test_form4_keys_do_not_move_the_build_hash(update: dict[str, Any]) -> None:
    """#2994, #3012: every Form 4 writer key is classified as excluded, so setting one
    leaves the incremental EDGAR build's hash (and so its gate) as it was."""
    base = Settings(_env_file=None)
    changed = base.model_copy(update={"events": base.events.model_copy(update=update)})
    assert module.build_fingerprint(changed).hash == module.build_fingerprint(base).hash


def test_no_form4_key_is_hashed() -> None:
    form4 = {
        k
        for k in (*module.HASHED_SETTINGS_KEYS, *module.EXCLUDED_SETTINGS_KEYS)
        if k.startswith("events.form4_")
    }
    assert form4
    assert form4 <= set(module.EXCLUDED_SETTINGS_KEYS)


# --- additive_statement_change (T365a, #2826) ---------------------------------


def _with_edgar(settings: Settings, **update: Any) -> Settings:
    return settings.model_copy(update={"edgar": settings.edgar.model_copy(update=update)})


def _row(settings: Settings, *, payload: bool = True) -> dict[str, Any]:
    fingerprint = module.build_fingerprint(settings)
    per_name = dict(fingerprint.per_name)
    if not payload:
        per_name = {k: v for k, v in per_name.items() if k not in module.STORED_STATEMENT_KEYS}
    return {"hash": fingerprint.hash, "per_name": per_name}


def _pre_2826() -> Settings:
    base = Settings(_env_file=None)
    tags = {n: base.edgar.statement_tags[n] for n in PRE_2826_STATEMENT_FACTS}
    return _with_edgar(base, statement_tags=tags, statement_fact_units={})


def _added(settings: Settings) -> Settings:
    tags = {**settings.edgar.statement_tags, "net_income": ["us-gaap:NetIncomeLoss"]}
    units = {"eps_diluted": ["USD/shares"]}
    tags["eps_diluted"] = ["us-gaap:EarningsPerShareDiluted"]
    return _with_edgar(settings, statement_tags=tags, statement_fact_units=units)


def test_the_run_row_payload_holds_both_statement_keys() -> None:
    settings = Settings(_env_file=None)
    per_name = module.build_fingerprint(settings).per_name
    assert per_name["edgar.statement_tags"] == settings.edgar.statement_tags
    assert per_name["edgar.statement_fact_units"] == settings.edgar.statement_fact_units


def test_added_names_are_additive_against_a_row_with_the_payload() -> None:
    row = _row(_pre_2826())
    result = module.additive_statement_change(_added(_pre_2826()), row)
    assert result.ok
    assert result.added == ("net_income", "eps_diluted")


def test_a_row_without_the_payload_reads_against_pre_2826_names() -> None:
    row = _row(_pre_2826(), payload=False)
    result = module.additive_statement_change(_added(_pre_2826()), row)
    assert result.ok
    assert result.added == ("net_income", "eps_diluted")


def test_a_row_without_the_payload_refuses_when_the_base_is_not_the_eight() -> None:
    wider = _added(_pre_2826())
    assert not module.additive_statement_change(wider, _row(wider, payload=False)).ok


def test_a_chained_addition_uses_the_stored_names_as_base() -> None:
    first = _added(_pre_2826())
    tags = {**first.edgar.statement_tags, "cash": ["us-gaap:CashAndCashEquivalentsAtCarryingValue"]}
    second = _with_edgar(first, statement_tags=tags)
    result = module.additive_statement_change(second, _row(first))
    assert result.added == ("cash",)


def test_no_change_is_ok_with_nothing_added() -> None:
    settings = _pre_2826()
    result = module.additive_statement_change(settings, _row(settings))
    assert result.ok
    assert result.added == ()


def _refused(change: Settings, row: dict[str, Any]) -> bool:
    return not module.additive_statement_change(change, row).ok


def test_a_changed_list_unit_or_form_is_not_additive() -> None:
    base = _pre_2826()
    row = _row(base)
    tags = {**base.edgar.statement_tags, "revenue": ["us-gaap:Revenues", "us-gaap:Other"]}
    assert _refused(_with_edgar(base, statement_tags=tags), row)
    assert _refused(_with_edgar(base, statement_fact_units={"revenue": ["EUR"]}), row)
    assert _refused(_with_edgar(base, statement_forms=[*base.edgar.statement_forms, "8-K"]), row)
    assert _refused(_with_edgar(base, statement_units=["USD", "EUR"]), row)


def test_a_removed_base_name_is_not_additive() -> None:
    base = _pre_2826()
    tags = dict(base.edgar.statement_tags)
    del tags["revenue"]
    assert _refused(_with_edgar(base, statement_tags=tags), _row(base))


def test_a_changed_unit_on_a_base_name_alongside_an_addition_is_not_additive() -> None:
    base = _pre_2826()
    row = _row(base)
    changed = _added(base)
    changed = _with_edgar(changed, statement_fact_units={"revenue": ["EUR"]})
    assert _refused(changed, row)


def test_any_other_hashed_key_is_not_additive() -> None:
    base = _pre_2826()
    row = _row(base)
    for key in module.HASHED_SETTINGS_KEYS:
        if key in module.STORED_STATEMENT_KEYS:
            continue
        assert _refused(_added(_changed(base, key)), row), key


def test_statement_version_cache_versions_rules_and_schema_are_not_additive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _pre_2826()
    row = _row(base)
    change = _added(base)
    for name in module.CACHE_VERSION_NAMES:
        with monkeypatch.context() as patch:
            patch.setattr(edgar_source, name, getattr(edgar_source, name) + 1)
            assert _refused(change, row), name
    with monkeypatch.context() as patch:
        patch.setattr(module, "BUILD_RULES_VERSION", module.BUILD_RULES_VERSION + 1)
        assert _refused(change, row)
    with monkeypatch.context() as patch:
        patch.setattr(module, "EDGAR_SCHEMA_VERSION", module.EDGAR_SCHEMA_VERSION + 1)
        assert _refused(change, row)


def test_the_default_names_are_additive_over_a_store_that_holds_the_eight() -> None:
    """#3792: the shipped defaults add operating income, cash and capex to a store
    seeded with the eight, so the scoped backfill (not `--rebuild-index`) is the
    path; the eight names stay as they were."""
    result = module.additive_statement_change(Settings(_env_file=None), _row(_pre_2826()))
    assert result.ok, result.refusal
    for name in ("operating_income", "cash", "capex"):
        assert name in result.added
    assert not set(PRE_2826_STATEMENT_FACTS) & set(result.added)


def test_delisting_floor_is_hashed_only_off_its_default() -> None:
    """#3814: the default floor leaves the hash as it was; a changed one moves it."""
    from datetime import date

    settings = Settings(_env_file=None)
    base = module.build_fingerprint(settings).hash
    edgar = settings.edgar.model_copy(update={"delisting_documents_since": date(2018, 1, 1)})
    moved = module.build_fingerprint(settings.model_copy(update={"edgar": edgar})).hash
    assert moved != base


# --- Per-stage rules digests (data processing v2, #4035 req 3, DP4a) ----------------


def _downstream(stages: set[str]) -> set[str]:
    """`stages` plus every stage whose `upstream` names one of them, transitively."""
    moved = set(stages)
    for stage, rules in module.STAGE_RULES.items():
        if moved & set(rules.upstream):
            moved.add(stage)
    return moved


def _moved(before: dict[str, str], after: dict[str, str]) -> set[str]:
    return {stage for stage in before if before[stage] != after[stage]}


def _stage_keys() -> list[str]:
    return sorted({key for rules in module.STAGE_RULES.values() for key in rules.settings})


def test_the_stages_are_the_specs_nine() -> None:
    assert module.STAGES == (
        "index",
        "master",
        "facts",
        "statements",
        "events",
        "sec_forms_13d",
        "form4",
        "sec_forms_subject",
        "cross",
    )


def test_every_hashed_key_belongs_to_a_stage() -> None:
    staged = set(_stage_keys())
    assert set(module.HASHED_SETTINGS_KEYS) <= staged


def test_every_cache_version_belongs_to_a_stage() -> None:
    staged = {name for rules in module.STAGE_RULES.values() for name in rules.cache_versions}
    assert set(module.CACHE_VERSION_NAMES) <= staged
    assert staged <= set(module.CACHE_VERSION_NAMES)


def test_every_stage_key_is_classified_and_unhashed_ones_are_named() -> None:
    """The keys a stage takes beyond the global hash are named here: the Form 4 writer
    keys (SEC-forms stages only) and `master.chain_max_price_ratio`, which only health
    reads but the spec lists among `cross`'s `master.chain_*` keys."""
    staged = set(_stage_keys())
    assert staged - set(module.HASHED_SETTINGS_KEYS) == {
        "master.chain_max_price_ratio",
        *(k for k in staged if k.startswith("events.form4_")),
    }
    sec_stages = {"sec_forms_13d", "form4", "sec_forms_subject"}
    for stage, rules in module.STAGE_RULES.items():
        if stage not in sec_stages:
            assert not any(k.startswith("events.form4_") for k in rules.settings), stage


def test_every_events_key_is_in_a_stage_or_excluded_by_name() -> None:
    staged = set(_stage_keys())
    excluded = set(module.STAGE_EXCLUDED_EVENTS_KEYS)
    actual = {f"events.{key}" for key in EventsConfig.model_fields}
    assert not staged & excluded
    assert {k for k in staged | excluded if k.startswith("events.")} == actual
    assert "events.form4_bulk_order_sample" in module.STAGE_RULES["form4"].settings


def test_the_global_hash_is_byte_identical_beside_the_stage_digests() -> None:
    settings = Settings(_env_file=None)
    module.stage_rules_digests(settings)
    assert module.build_fingerprint(settings).hash == MAIN_DEFAULT_HASH


# Pinned at their introduction (DP4a, #4048). A builder rule change bumps its stage's
# `*_RULES_VERSION` (and, while `edgar.units_enabled` is off, BUILD_RULES_VERSION too)
# and re-pins here. #4093 bumped STATEMENTS_RULES_VERSION to 14 alone (at 13 the
# statements digest is 640341c6108d5795): the change is the batch writer's, which the
# legacy nightly never runs, so BUILD_RULES_VERSION stays.
MAIN_DEFAULT_STAGE_DIGESTS = {
    "index": "4de1464f61feccf4",
    "master": "902b9e34e74dd9d2",
    "facts": "444a47b10df73627",
    "statements": "c0a4ac8245c8449d",
    "events": "84f5810d37f8b8ae",
    "sec_forms_13d": "be2d0c048c31d065",
    "form4": "2f633a6f31f56fbb",
    "sec_forms_subject": "02b2b8c0e8749204",
    "cross": "b41d57a5422d5c32",
}


def test_stage_digests_at_defaults_are_pinned() -> None:
    digests = module.stage_rules_digests(Settings(_env_file=None))
    assert digests == MAIN_DEFAULT_STAGE_DIGESTS
    assert all(len(d) == module.STAGE_DIGEST_HEX == 16 for d in digests.values())
    assert all(int(d, 16) >= 0 for d in digests.values())


def test_stage_rules_digest_reads_one_stage_and_refuses_an_unknown_one() -> None:
    settings = Settings(_env_file=None)
    digests = module.stage_rules_digests(settings)
    for stage in module.STAGES:
        assert module.stage_rules_digest(settings, stage) == digests[stage]
    with pytest.raises(KeyError):
        module.stage_rules_digest(settings, "prices")


@pytest.mark.parametrize("key", _stage_keys())
def test_a_stage_key_moves_only_its_stages_and_their_downstream(key: str) -> None:
    settings = Settings(_env_file=None)
    owners = {s for s, rules in module.STAGE_RULES.items() if key in rules.settings}
    moved = _moved(
        module.stage_rules_digests(settings), module.stage_rules_digests(_changed(settings, key))
    )
    assert moved == _downstream(owners)


@pytest.mark.parametrize("name", module.CACHE_VERSION_NAMES)
def test_a_cache_version_moves_only_its_stage_and_downstream(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    settings = Settings(_env_file=None)
    before = module.stage_rules_digests(settings)
    monkeypatch.setattr(edgar_source, name, getattr(edgar_source, name) + 1)
    owners = {s for s, rules in module.STAGE_RULES.items() if name in rules.cache_versions}
    assert _moved(before, module.stage_rules_digests(settings)) == _downstream(owners)


@pytest.mark.parametrize(
    "constant", sorted({rules.rules_version for rules in module.STAGE_RULES.values()})
)
def test_a_stage_rules_version_moves_only_its_stages_and_downstream(
    monkeypatch: pytest.MonkeyPatch, constant: str
) -> None:
    settings = Settings(_env_file=None)
    before = module.stage_rules_digests(settings)
    global_before = module.build_fingerprint(settings).hash
    assert getattr(module, constant) == (14 if constant == "STATEMENTS_RULES_VERSION" else 13)
    monkeypatch.setattr(module, constant, getattr(module, constant) + 1)
    owners = {s for s, rules in module.STAGE_RULES.items() if rules.rules_version == constant}
    assert _moved(before, module.stage_rules_digests(settings)) == _downstream(owners)
    assert module.build_fingerprint(settings).hash == global_before


def test_master_rules_make_facts_statements_events_and_cross_stale_only() -> None:
    assert _downstream({"master"}) == {"master", "facts", "statements", "events", "cross"}
    assert _downstream({"facts"}) == {"facts", "cross"}


def test_event_forms_moves_only_events() -> None:
    settings = Settings(_env_file=None)
    moved = _moved(
        module.stage_rules_digests(settings),
        module.stage_rules_digests(_changed(settings, "edgar.event_forms")),
    )
    assert moved == {"events"}


def test_edgar_schema_version_moves_every_table_writing_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(_env_file=None)
    before = module.stage_rules_digests(settings)
    monkeypatch.setattr(module, "EDGAR_SCHEMA_VERSION", module.EDGAR_SCHEMA_VERSION + 1)
    # `cross` writes no table and takes no schema version, but moves with master's.
    assert not module.STAGE_RULES["cross"].edgar_schema
    assert _moved(before, module.stage_rules_digests(settings)) == set(module.STAGES)


def test_build_rules_version_and_store_schema_leave_stage_digests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(_env_file=None)
    before = module.stage_rules_digests(settings)
    monkeypatch.setattr(module, "BUILD_RULES_VERSION", module.BUILD_RULES_VERSION + 1)
    monkeypatch.setattr(schema, "CURRENT_SCHEMA_VERSION", schema.CURRENT_SCHEMA_VERSION + 1)
    assert module.stage_rules_digests(settings) == before


@pytest.mark.parametrize(
    "key", ("master.chains", "edgar.class_member_overrides", "edgar.cache_dir")
)
def test_per_name_and_transport_keys_leave_stage_digests(key: str) -> None:
    settings = Settings(_env_file=None)
    assert module.stage_rules_digests(_changed(settings, key)) == module.stage_rules_digests(
        settings
    )


def test_every_stage_names_a_known_rules_constant() -> None:
    for rules in module.STAGE_RULES.values():
        assert rules.rules_version in module._RULES_VERSIONS
        assert module._RULES_VERSIONS[rules.rules_version]() == getattr(module, rules.rules_version)
