"""Pure rule identity for an incremental EDGAR build (#2629).

The per-name exceptions are returned separately: T323 compares them with the
last successful run and touches their CIKs without invalidating every issuer.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from tradepartner.adapters import edgar_source
from tradepartner.config import Settings
from tradepartner.config_edgar import PRE_2826_STATEMENT_FACTS, STATEMENT_TAG_APPENDS
from tradepartner.store.listing_reviews import reviewed_listings

# Bump when a builder changes its derivation from unchanged inputs. Cache
# versions below are read from their owners at call time, never copied.
# 12: #3325, fact class matching ignores later-known and retracted listing titles;
# 11: #3390, a notes-only issuer's first note takes a suffixed id, not the main id;
# 10: #3362, a relisting successor id starts at its 8-A12B session;
# 9: #3363, split-off tracking classes (stale relistings dropped, dropped classes end);
# 8: #3190, a class conflict fails closed with no pre-cover 10-K;
# 7: #3076, issuer_class tags and rule 8 waits for a SIC or periodic report;
# 6: #3084, issuer HTML Form 25s and unit/comma class titles; 5: #3056
BUILD_RULES_VERSION = 12

# The store-schema version the EDGAR-derived tables are fingerprinted under (#4029).
# Bump it by hand only when a migration changes the shape or meaning of an
# EDGAR-derived table (`EDGAR_DERIVED_TABLES` in tests/store/test_edgar_schema_guard.py:
# filing_index, securities, listings, delistings, facts, statement_facts,
# filing_events, successor_chains, classifications, ...). A migration to any other
# table (paper, lab, research, orders) leaves it alone, so it forces no reseed.
# 49 is the version the production seed was fingerprinted under; the hash is unchanged.
EDGAR_SCHEMA_VERSION = 49

HASHED_SETTINGS_KEYS = (
    "benchmarks",
    "calendar.start",
    "calendar.end",
    "master.transfer_window_sessions",
    "master.reorganisation_window_sessions",
    "master.snapshot_relisting_lag_days",
    "master.issuer_forms",
    "master.static_columns",
    "master.chain_window_sessions",
    "edgar.index_first_year",
    "edgar.index_settle_days",
    "edgar.cover_page_forms",
    "edgar.fsn_first_year",
    "edgar.header_forms",
    "edgar.header_first_year",
    "edgar.statement_facts_enabled",
    "edgar.statement_tags",
    "edgar.statement_forms",
    "edgar.statement_units",
    "edgar.statement_fact_units",
    "edgar.filing_events_enabled",
    "edgar.event_forms",
    "edgar.title_fallback",
    "edgar.exchange_axis_listings",
    "edgar.cover_split_contexts",
    "edgar.class_member_link",
    "edgar.dead_class_filings",
    "edgar.lettered_member_max_minor_share",
    "edgar.filename_listings",
    "edgar.filename_listings_since",
    "edgar.filename_listing_forms",
    "edgar.filename_document_max_bytes",
    "edgar.form25_html_max_bytes",
    "edgar.delisting_documents_since",  # #3814: hashed only off its default
    "events.sec_forms",
    "events.sec_forms_enabled",
    "events.sec_forms_backfill_start",
)

PER_NAME_KEYS = (
    "master.chains",
    "master.chains_dismissed",
    "master.keep_successors",
    "edgar.class_member_overrides",
    "edgar.filename_listings_refused",
)

#: The reviewed listing rows (`store.listing_reviews`, #3293) as a per-name
#: list outside the settings: an edit to the packaged file touches only the
#: CIKs its entries name, like an edit to `master.chains`.
REVIEWED_LISTINGS_KEY = "master.reviewed_listings"

# Hashed, and also stored whole on the run row beside the per-name lists, so a later
# run knows its base names (#2826). They are not in PER_NAME_KEYS: an edit to them
# trips the gate, and only `additive_statement_change` may excuse a pure addition.
STORED_STATEMENT_KEYS = ("edgar.statement_tags", "edgar.statement_fact_units")

# Explicit decisions for the pin test. Transport, fetch policy, failure
# reporting, and health thresholds do not change a builder's derived rows.
EXCLUDED_SETTINGS_KEYS = (
    "edgar.statement_scale_guard_enabled",  # #4124: read-time filter, stored rows unchanged
    "edgar.statement_scale_factor",
    "edgar.statement_scale_tolerance",
    "edgar.statement_scale_recover_factor",
    "edgar.fence_failed_filings",  # #3550: failure policy; a fenced CIK keeps its stored rows
    "master.chain_max_price_ratio",
    "edgar.cache_dir",
    "edgar.requests_per_second",
    "edgar.shared_rate_limit",  # #3544: request pacing only
    "edgar.rate_lock_path",  # #3544: machine path, never hashed
    "edgar.retry_backoff_seconds",
    "edgar.request_timeout_seconds",
    "edgar.header_bytes",
    "edgar.max_retry_after_seconds",
    "edgar.retry_max_attempts",
    "edgar.retry_backoff_cap_seconds",
    "edgar.rate_limit_wait_seconds",
    "edgar.bulk_stamp_threshold_ciks",
    "edgar.bulk_stamps_enabled",
    "edgar.stamp_sgml_check",
    "edgar.unstampable_retry_days",  # #2865: when to stop re-asking a stamp, as above.
    "edgar.stamp_sgml_fallback_runs",
    "edgar.stamp_header_bytes",
    "edgar.max_filing_failures",
    "edgar.min_failed_filings",
    "edgar.max_failed_filing_share",
    "edgar.max_validation_listed",
    "edgar.incremental_index",  # T323 adds the gate's on/off switch.
    "edgar.units_enabled",  # #4035 req 15: v2 or today's path, not a derivation rule.
    "edgar.reconcile_recent_quarters",  # T319b: which quarters to re-read, not a build rule.
    "edgar.verify_rotation_days",  # Health sampling window, not a derivation rule.
    "edgar.statement_backfill_chunk_ciks",  # T365: chunk size, not a derivation rule.
    "edgar.filename_fetch_workers",  # #2932: fetch concurrency, not a derivation rule.
    "edgar.stamp_fetch_workers",  # #3931: fetch concurrency, not a derivation rule.
    "edgar.filename_fetch_max_failed_share",  # #2932: a failure threshold.
    "edgar.filename_fetch_outage_ciks",  # #2934: a failure threshold.
    # #2994, #3012: the Form 4 writer is not a builder this fingerprint guards (only
    # `ingest._form4_bulk` reads these), so its routing, multi-owner and rule 5 keys
    # change Form 4 rows but no index row, and do not move the build hash.
    "events.form4_xml_price_below",
    "events.form4_zero_price_xml_codes",
    "events.form4_multi_owner_xml",
    "events.form4_compare_trusted",
    "events.form4_compare_decimals",
    "events.form4_compare_tolerance",
    "events.form4_compare_threshold",
)

CACHE_VERSION_NAMES = (
    "PARSER_VERSION",
    "COVER_VERSION",
    "HEADER_VERSION",
    "DELISTING_VERSION",
    "DELISTING_HTML_VERSION",  # #3084: a bump re-reads unread issuer HTML Form 25s
    "FSN_VERSION",
    "STAMPS_LAYOUT",
    # Not in the amendment's list of six, but a bump re-parses cached entries, so
    # leaving them out would rebuild only touched CIKs (quant-auditor, #2641).
    "STATEMENT_VERSION",
    "FILENAME_VERSION",
)


@dataclass(frozen=True)
class BuildFingerprint:
    """The global hash and independently diffable per-name settings."""

    hash: str
    per_name: dict[str, Any]


def _setting(settings: Settings, key: str) -> Any:
    value: Any = settings
    for part in key.split("."):
        value = getattr(value, part)
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


# Keys that enter the hashed payload only when non-empty, so adding the key
# leaves the hash at defaults byte-identical (#2826, as the statement cache key).
_HASHED_WHEN_NON_EMPTY = frozenset({"edgar.statement_fact_units"})
# #3814: hashed only when it differs from the default floor, so the stored
# hash is unchanged at 2015-01-01 and a later change is still caught.
_HASHED_WHEN_NON_DEFAULT = {"edgar.delisting_documents_since": date(2015, 1, 1)}


def build_fingerprint(settings: Settings) -> BuildFingerprint:
    """Hash global build rules and return per-name lists outside the hash."""
    hashed = {
        key: _setting(settings, key)
        for key in HASHED_SETTINGS_KEYS
        if (key not in _HASHED_WHEN_NON_EMPTY or _setting(settings, key))
        and (
            key not in _HASHED_WHEN_NON_DEFAULT
            or _setting(settings, key) != _HASHED_WHEN_NON_DEFAULT[key]
        )
    }
    payload = {
        "build_rules": BUILD_RULES_VERSION,
        "cache_versions": {name: getattr(edgar_source, name) for name in CACHE_VERSION_NAMES},
        "schema_version": EDGAR_SCHEMA_VERSION,
        "settings": hashed,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return BuildFingerprint(
        hash=hashlib.sha256(encoded).hexdigest(),
        per_name={
            **{key: _setting(settings, key) for key in (*PER_NAME_KEYS, *STORED_STATEMENT_KEYS)},
            REVIEWED_LISTINGS_KEY: [row.entry for row in reviewed_listings()],
        },
    )


# --- Per-stage rules digests (data processing v2, #4035 req 3, DP4a) -----------------
#
# Each unit stage of `docs/specs/data-processing-v2.md` gets its own rules digest, so a
# rule change makes only its own stage's units stale (plus the per-CIK stages downstream
# of `master` when it is a master rule). They sit beside the global `build_fingerprint`,
# which is unchanged and stays for the legacy `edgar_index` row (req 15).
#
# `BUILD_RULES_VERSION` splits into these constants, all starting at 13. While
# `edgar.units_enabled` is off, a builder PR bumps BUILD_RULES_VERSION as today *and* its
# stage's constant here; the pinned stage digests in tests/store/test_build_fingerprint.py
# make either bump a reviewed edit.
INDEX_RULES_VERSION = 13
MASTER_RULES_VERSION = 13
FACTS_RULES_VERSION = 13
STATEMENTS_RULES_VERSION = 13
EVENTS_RULES_VERSION = 13
SEC_FORMS_RULES_VERSION = 13
CROSS_RULES_VERSION = 13

#: Length of a stage rules digest in hex characters (the `work_units` column).
STAGE_DIGEST_HEX = 16

_SEC_FORMS_SETTINGS = (
    "events.sec_forms",
    "events.sec_forms_enabled",
    "events.sec_forms_backfill_start",
    "events.form4_xml_price_below",
    "events.form4_zero_price_xml_codes",
    # Which accessions are XML-sampled and checked against bulk; a disagreeing sample
    # is written from the XML (`form4_bulk_route`), so it changes stored Form 4 rows.
    "events.form4_bulk_order_sample",
    "events.form4_multi_owner_xml",
    "events.form4_compare_trusted",
    "events.form4_compare_decimals",
    "events.form4_compare_tolerance",
    "events.form4_compare_threshold",
)

#: `events.*` keys no stage digest takes, each with its reason. A test requires every
#: `EventsConfig` field to be in a stage or here, so a new writer key is decided.
STAGE_EXCLUDED_EVENTS_KEYS = (
    "events.sec_forms_read_enabled",  # read side only (store/asof.py)
    "events.form4_min_transaction_date",  # read side only (asof, explore frame)
    "events.form4_after_acceptance_days",  # read side only (asof, explore frame)
    "events.sec_forms_max_requests",  # fetch budget (spec: kept out of every digest)
    "events.form4_bulk_max_member_bytes",  # refusal cap on a member, not a derivation
    "events.sec_forms_current_days",  # fetch scope of the current step (#4096), not a rule
    "events.sec_forms_catchup_max_days",  # catch-up refusal bound (#4096), not a rule
    "events.sec_forms_catchup_horizon_seconds",  # catch-up yield timing (#4096)
)


@dataclass(frozen=True)
class StageRules:
    """What one unit stage's rules digest covers (the spec's "Rules digest" column).

    `settings` are dotted settings keys, `cache_versions` are `edgar_source`
    constants, `rules_version` names a module constant here, `edgar_schema` folds in
    `EDGAR_SCHEMA_VERSION`, and `upstream` names stages whose rules digest is folded
    in, so a change to their rules makes this stage stale too.
    """

    settings: tuple[str, ...]
    cache_versions: tuple[str, ...]
    rules_version: str
    edgar_schema: bool
    upstream: tuple[str, ...] = ()


#: Stage -> rules. `master` takes every hashed `master.*` key, `benchmarks`, the
#: calendar and the master-side `edgar.*` keys; `facts`, `statements` and `events`
#: carry the master digest (req 3). `cross` carries the master and facts digests: its
#: chain-candidate and unmatched clauses are computed from their builds, so a rule
#: change there must restale it although no input digest moves.
#: `EDGAR_SCHEMA_VERSION` enters every stage that writes an EDGAR-derived table,
#: `index` and the SEC-forms stages included, so a schema change never leaves a unit
#: falsely current; `cross` writes no table.
STAGE_RULES: dict[str, StageRules] = {
    "index": StageRules(
        settings=(
            "edgar.index_first_year",
            "edgar.index_settle_days",
            "master.issuer_forms",
            "events.sec_forms",
        ),
        cache_versions=("STAMPS_LAYOUT",),
        rules_version="INDEX_RULES_VERSION",
        edgar_schema=True,
    ),
    "master": StageRules(
        settings=(
            "benchmarks",
            "calendar.start",
            "calendar.end",
            "master.transfer_window_sessions",
            "master.reorganisation_window_sessions",
            "master.snapshot_relisting_lag_days",
            "master.issuer_forms",
            "master.static_columns",
            "master.chain_window_sessions",
            "edgar.cover_page_forms",
            "edgar.fsn_first_year",
            "edgar.header_forms",
            "edgar.header_first_year",
            "edgar.title_fallback",
            "edgar.exchange_axis_listings",
            "edgar.cover_split_contexts",
            "edgar.filename_listings",
            "edgar.filename_listings_since",
            "edgar.filename_listing_forms",
            "edgar.filename_document_max_bytes",
            "edgar.form25_html_max_bytes",
            "edgar.delisting_documents_since",
        ),
        cache_versions=(
            "COVER_VERSION",
            "HEADER_VERSION",
            "DELISTING_VERSION",
            "DELISTING_HTML_VERSION",
            "FSN_VERSION",
            "FILENAME_VERSION",
        ),
        rules_version="MASTER_RULES_VERSION",
        edgar_schema=True,
    ),
    "facts": StageRules(
        settings=(
            "edgar.class_member_link",
            "edgar.dead_class_filings",
            "edgar.lettered_member_max_minor_share",
        ),
        cache_versions=("PARSER_VERSION",),
        rules_version="FACTS_RULES_VERSION",
        edgar_schema=True,
        upstream=("master",),
    ),
    "statements": StageRules(
        settings=(
            "edgar.statement_facts_enabled",
            "edgar.statement_tags",
            "edgar.statement_forms",
            "edgar.statement_units",
            "edgar.statement_fact_units",
        ),
        cache_versions=("STATEMENT_VERSION",),
        rules_version="STATEMENTS_RULES_VERSION",
        edgar_schema=True,
        upstream=("master",),
    ),
    "events": StageRules(
        settings=("edgar.filing_events_enabled", "edgar.event_forms"),
        cache_versions=(),
        rules_version="EVENTS_RULES_VERSION",
        edgar_schema=True,
        upstream=("master",),
    ),
    "sec_forms_13d": StageRules(
        settings=_SEC_FORMS_SETTINGS,
        cache_versions=(),
        rules_version="SEC_FORMS_RULES_VERSION",
        edgar_schema=True,
    ),
    "form4": StageRules(
        settings=_SEC_FORMS_SETTINGS,
        cache_versions=(),
        rules_version="SEC_FORMS_RULES_VERSION",
        edgar_schema=True,
    ),
    "sec_forms_subject": StageRules(
        settings=_SEC_FORMS_SETTINGS,
        cache_versions=(),
        rules_version="SEC_FORMS_RULES_VERSION",
        edgar_schema=True,
    ),
    "cross": StageRules(
        settings=(
            "master.chain_window_sessions",
            "master.chain_max_price_ratio",
            "benchmarks",
        ),
        cache_versions=(),
        rules_version="CROSS_RULES_VERSION",
        edgar_schema=False,
        upstream=("master", "facts"),
    ),
}

#: Each rules constant by name, read at call time (so a patched constant is seen).
_RULES_VERSIONS: dict[str, Callable[[], int]] = {
    "INDEX_RULES_VERSION": lambda: INDEX_RULES_VERSION,
    "MASTER_RULES_VERSION": lambda: MASTER_RULES_VERSION,
    "FACTS_RULES_VERSION": lambda: FACTS_RULES_VERSION,
    "STATEMENTS_RULES_VERSION": lambda: STATEMENTS_RULES_VERSION,
    "EVENTS_RULES_VERSION": lambda: EVENTS_RULES_VERSION,
    "SEC_FORMS_RULES_VERSION": lambda: SEC_FORMS_RULES_VERSION,
    "CROSS_RULES_VERSION": lambda: CROSS_RULES_VERSION,
}

#: The unit stages, in dependency order (every `upstream` stage precedes its users).
STAGES = tuple(STAGE_RULES)


def _stage_settings(settings: Settings, keys: tuple[str, ...]) -> dict[str, Any]:
    """The keys' values, under the global hash's when-non-empty/non-default rules."""
    hashed: dict[str, Any] = {}
    for key in keys:
        value = _setting(settings, key)
        if key in _HASHED_WHEN_NON_EMPTY and not value:
            continue
        if key in _HASHED_WHEN_NON_DEFAULT and value == _HASHED_WHEN_NON_DEFAULT[key]:
            continue
        hashed[key] = value
    return hashed


def stage_rules_digests(settings: Settings) -> dict[str, str]:
    """Return every unit stage's rules digest (16 hex), keyed by stage.

    Pure: reads the settings, the `edgar_source` cache versions and this module's
    rules constants at call time. A stage's digest moves when one of its own keys or
    versions moves, or when an `upstream` stage's digest moves. The global
    `build_fingerprint` is not an input, so neither moves the other.
    """
    digests: dict[str, str] = {}
    for stage, rules in STAGE_RULES.items():
        payload: dict[str, Any] = {
            "stage": stage,
            "rules_version": _RULES_VERSIONS[rules.rules_version](),
            "cache_versions": {n: getattr(edgar_source, n) for n in rules.cache_versions},
            "settings": _stage_settings(settings, rules.settings),
            "upstream": {name: digests[name] for name in rules.upstream},
        }
        if rules.edgar_schema:
            payload["schema_version"] = EDGAR_SCHEMA_VERSION
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        digests[stage] = hashlib.sha256(encoded.encode()).hexdigest()[:STAGE_DIGEST_HEX]
    return digests


def stage_rules_digest(settings: Settings, stage: str) -> str:
    """Return one stage's rules digest; raises `KeyError` for an unknown stage."""
    if stage not in STAGE_RULES:
        raise KeyError(f"unknown unit stage {stage!r}")
    return stage_rules_digests(settings)[stage]


def prior_statement_digests(settings: Settings) -> dict[str, frozenset[str]]:
    """The `statements` digests of earlier tag generations, with the tags added since (#4221).

    `config_edgar.STATEMENT_TAG_APPENDS` lists, oldest first, each change that only
    appended tags to the end of a fact's list. For each earlier generation this cuts
    the later appends off the configured lists and returns that cut's `statements`
    digest, keyed to the `taxonomy:tag` names appended after it. A unit built under
    such a digest differs from one built now only by those tags, so it is stale
    exactly when its filer's company facts carry one of them.

    Returns `{}` (every old digest stays whole-stage stale) when the configured lists
    do not end with the registered appends, in order, so a settings override or a
    registry that does not describe the lists never scopes anything.
    """
    current = stage_rules_digest(settings, "statements")
    tags = settings.edgar.statement_tags
    out: dict[str, frozenset[str]] = {}
    for generation in range(len(STATEMENT_TAG_APPENDS)):
        later = STATEMENT_TAG_APPENDS[generation:]
        cut: dict[str, list[str]] = {}
        added: set[str] = set()
        for name, listed in tags.items():
            removed = [tag for step in later for tag in step.get(name, ())]
            if removed and (len(removed) >= len(listed) or listed[-len(removed) :] != removed):
                return {}
            cut[name] = listed[: len(listed) - len(removed)]
            added.update(removed)
        if any(name not in tags for step in later for name in step):
            return {}
        edgar = settings.edgar.model_copy(update={"statement_tags": cut})
        digest = stage_rules_digest(settings.model_copy(update={"edgar": edgar}), "statements")
        if digest != current and added:
            out[digest] = frozenset(added)
    return out


@dataclass(frozen=True)
class AdditiveChange:
    """The outcome of `additive_statement_change`: the added names, or why not."""

    added: tuple[str, ...] = ()
    refusal: str | None = None

    @property
    def ok(self) -> bool:
        """True when the only change since the last `ok` run adds statement names."""
        return self.refusal is None


def additive_statement_change(settings: Settings, last_ok_row: Mapping[str, Any]) -> AdditiveChange:
    """Return the statement names added since the last `ok` run, or the refusal (#2826).

    `last_ok_row` holds `hash` (the run's rule fingerprint) and `per_name` (the
    stored per-name values). The fingerprint is recomputed with `statement_tags`
    and `statement_fact_units` cut to the base names: those stored on the row, or
    `PRE_2826_STATEMENT_FACTS` for a row without them. An exact match with the
    row's hash means nothing else moved (any other hashed key, a cache, rules or
    schema version, a changed list, unit, form or `STATEMENT_VERSION` all differ).
    """
    stored = (last_ok_row.get("per_name") or {}).get("edgar.statement_tags")
    base = tuple(stored) if isinstance(stored, Mapping) else PRE_2826_STATEMENT_FACTS
    base_set = frozenset(base)
    edgar = settings.edgar
    restricted = settings.model_copy(
        update={
            "edgar": edgar.model_copy(
                update={
                    "statement_tags": {
                        n: v for n, v in edgar.statement_tags.items() if n in base_set
                    },
                    "statement_fact_units": {
                        n: v for n, v in edgar.statement_fact_units.items() if n in base_set
                    },
                }
            )
        }
    )
    if build_fingerprint(restricted).hash != last_ok_row.get("hash"):
        return AdditiveChange(
            refusal=(
                "the build fingerprint changed by more than added statement names; "
                "run --rebuild-index"
            )
        )
    return AdditiveChange(added=tuple(n for n in edgar.statement_tags if n not in base_set))
