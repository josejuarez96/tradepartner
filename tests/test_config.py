"""Tests for tradepartner.config.

Every default asserted here mirrors the "Config keys" lists in
docs/specs/data-foundation.md and docs/specs/backtest.md (Phase 3, T30).
`store.path` and `edgar.cache_dir` are not given explicit defaults in the
spec; T1 picked conservative ones under the gitignored `data/` directory.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import get_args

import pytest
from pydantic import BaseModel, ValidationError

from tradepartner import config
from tradepartner.config import (
    _DEFAULT_SWEEPABLE_KEYS,
    ALLOWED_AXIS_PREFIXES,
    ENGINE_FAMILIES,
    FAMILIES,
    FAMILY_PARENTS,
    FAMILY_SIGNAL_SECTIONS,
    FORBIDDEN_AXIS_PREFIXES,
    FROZEN_EXECUTION_KEYS,
    FROZEN_PAPER_KEYS,
    MAIN_BOOK_ID,
    PAPER_FAMILIES,
    AlpacaConfig,
    CombinedConfig,
    CostsConfig,
    EdgarConfig,
    ExecutionConfig,
    HypothesisFamily,
    PaperConfig,
    PortfolioConfig,
    ProfitabilityConfig,
    ReferenceName,
    RiskConfig,
    Settings,
    StrategyConfig,
    _default_env_file,
    _settings_has_key,
    clean_message,
    kill_wait_seconds,
    paper_key_variable_names,
    parse_reference_name,
    render_validation_errors,
    secret_values,
)
from tradepartner.execution.reconcile_run import frozen_risk
from tradepartner.store.journal import PaperWindowRow
from tradepartner.store.schema import DEFAULT_BOOK_ID


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate every test from the real shell environment.

    Every variable `Settings` reads is cleared, found from its fields, so a new
    key or a nested one such as `STORE__PATH` is covered without a list edit (#360).
    `TRADEPARTNER_ENV_FILE` is kept: `tests/conftest.py` points it at a missing
    file so a bare `Settings()` never reads the real `.env` (#3623).
    """
    fields = {name.upper() for name in Settings.model_fields}
    nested = tuple(f"{name}__" for name in fields)
    for key in list(os.environ):
        upper = key.upper()
        if upper in fields or upper.startswith(nested):
            monkeypatch.delenv(key)


def _settings() -> Settings:
    # Ignore any real .env on disk so defaults are what's actually asserted;
    # the "no .env present" acceptance criterion has its own dedicated test.
    return Settings(_env_file=None)


def test_settings_construct_with_no_env_file_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Import and load succeed with no `.env` present (acceptance criterion).

    The loader reads `.env` from the project root, not the CWD, so a checkout
    with a real `.env` needs the documented override to have none (#360).
    """
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.chdir(tmp_path)
    assert not _default_env_file().exists()
    settings = Settings()
    assert settings is not None
    assert settings.store.path == "data/tradepartner.duckdb"


def test_store_defaults() -> None:
    s = _settings()
    assert s.store.path == "data/tradepartner.duckdb"
    assert s.store.lock_retry_seconds == 60
    assert s.store.pre_migration_backups_to_keep == 2
    assert s.store.backup_disk_margin_bytes == 1_000_000_000
    assert s.store.orphan_backup_min_age_hours == 24


def test_pre_migration_backup_config_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORE__PRE_MIGRATION_BACKUPS_TO_KEEP", "1")
    monkeypatch.setenv("STORE__BACKUP_DISK_MARGIN_BYTES", "0")
    assert _settings().store.pre_migration_backups_to_keep == 1
    assert _settings().store.backup_disk_margin_bytes == 0
    with pytest.raises(ValidationError):
        Settings(_env_file=None, store={"pre_migration_backups_to_keep": 0})
    with pytest.raises(ValidationError):
        Settings(_env_file=None, store={"backup_disk_margin_bytes": -1})
    with pytest.raises(ValidationError):
        Settings(_env_file=None, store={"orphan_backup_min_age_hours": 0})


def test_calendar_defaults() -> None:
    s = _settings()
    assert s.calendar.start == date(1990, 1, 1)
    assert s.calendar.end == date(2035, 12, 31)


def test_ingest_defaults() -> None:
    s = _settings()
    assert s.ingest.settle_delay_minutes == 60
    assert s.ingest.reference_symbol == "SPY"
    assert s.ingest.max_missing_share == pytest.approx(0.05)
    assert s.ingest.max_dark_share == pytest.approx(1.0)  # #796: off until measured
    assert s.ingest.edgar_gap_lookback_sessions == 5


@pytest.mark.parametrize("value", [-1, 21])
def test_edgar_gap_lookback_is_bounded(value: int) -> None:
    with pytest.raises(ValidationError, match="edgar_gap_lookback_sessions"):
        Settings(_env_file=None, ingest={"edgar_gap_lookback_sessions": value})


def test_edgar_max_age_sessions_default_and_bounds() -> None:
    assert _settings().ingest.edgar_max_age_sessions == 3
    assert (
        Settings(
            _env_file=None, ingest={"edgar_max_age_sessions": 20}
        ).ingest.edgar_max_age_sessions
        == 20
    )
    for value in (0, 21, -1):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ingest={"edgar_max_age_sessions": value})


def test_fred_rate_defaults_and_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings()
    assert settings.fred_api_key is None
    assert settings.rates.series == ["DTB3"]
    assert settings.rates.max_stale_sessions == 3
    assert settings.rates.refetch_days == 10
    assert settings.rates.plausible_range_percent == [-1.0, 25.0]
    assert settings.rates.fred_timeout_seconds == 60.0
    assert settings.rates.fred_max_attempts == 4
    assert settings.rates.fred_backoff_seconds == 2.0
    assert settings.rates.fred_vintage_window_days == 365
    monkeypatch.setenv("FRED_API_KEY", "dummy-secret")
    monkeypatch.setenv("RATES__SERIES", '["DTB3", "DGS3MO"]')
    configured = _settings()
    assert configured.fred_api_key is not None
    assert configured.fred_api_key.get_secret_value() == "dummy-secret"
    assert configured.rates.series == ["DTB3", "DGS3MO"]


@pytest.mark.parametrize(
    "rates",
    [
        {"series": []},
        {"series": ["DTB3", "DTB3"]},
        {"max_stale_sessions": -1},
        {"refetch_days": 0},
        {"fred_timeout_seconds": 0},
        {"fred_timeout_seconds": float("nan")},
        {"fred_max_attempts": 0},
        {"fred_backoff_seconds": -1},
        {"fred_vintage_window_days": 0},
        {"fred_vintage_window_days": 1001},
        {"plausible_range_percent": [25.0, -1.0]},
        {"plausible_range_percent": [float("nan"), 25.0]},
    ],
)
def test_invalid_fred_rate_config_is_rejected(rates: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, rates=rates)


@pytest.mark.parametrize("value", [-0.1, 1.5, float("nan")])
def test_max_dark_share_must_be_a_share(value: float) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ingest={"max_dark_share": value})


@pytest.mark.parametrize(
    ("section", "field"),
    [
        ("ingest", "max_missing_share"),
        ("universe", "min_price"),
        ("store", "lock_retry_initial_delay_seconds"),
        ("store", "lock_retry_max_delay_seconds"),
    ],
)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_early_config_sections_refuse_non_finite_floats(
    section: str, field: str, value: float
) -> None:
    with pytest.raises(ValidationError, match=field):
        Settings(_env_file=None, **{section: {field: value}})


@pytest.mark.parametrize(
    "section",
    ["store", "ingest", "master", "universe", "adjust", "gap", "execution", "calendar"],
)
def test_early_config_sections_refuse_unknown_keys_without_echoing_values(section: str) -> None:
    with pytest.raises(ValidationError, match="mistyped_key") as excinfo:
        Settings(_env_file=None, **{section: {"mistyped_key": "MARKER-VALUE"}})
    assert "MARKER-VALUE" not in str(excinfo.value)


def test_edgar_defaults() -> None:
    s = _settings()
    # Anchored to the project root (T2 review round 2), not a bare relative
    # path: must be absolute and end with data/edgar_cache regardless of CWD.
    assert Path(s.edgar.cache_dir).is_absolute()
    assert Path(s.edgar.cache_dir) == Path(__file__).resolve().parents[1] / "data" / "edgar_cache"
    assert s.edgar.requests_per_second == pytest.approx(9.0)
    assert s.edgar.retry_backoff_seconds == pytest.approx(1.0)
    assert s.edgar.request_timeout_seconds == pytest.approx(30.0)
    assert s.edgar.header_bytes == 4096
    assert s.edgar.max_retry_after_seconds == pytest.approx(120.0)
    assert s.edgar.retry_max_attempts == 5
    assert s.edgar.retry_backoff_cap_seconds == pytest.approx(60.0)
    assert s.edgar.rate_limit_wait_seconds == pytest.approx(600.0)
    assert s.edgar.form25_html_max_bytes == 2_000_000


@pytest.mark.parametrize("max_bytes", [0, -1])
def test_edgar_form25_html_max_bytes_is_positive(max_bytes: int) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, edgar={"form25_html_max_bytes": max_bytes})


def test_edgar_filing_source_defaults() -> None:
    """T11b's keys: index scan start, quarter settle days, bulk-stamp threshold
    and the periodic forms whose cover pages are read."""
    s = _settings()
    assert s.edgar.index_first_year == 1993
    assert s.edgar.index_settle_days == 3
    assert s.edgar.unstampable_retry_days == 30
    assert s.edgar.reconcile_recent_quarters == 8
    assert s.edgar.bulk_stamp_threshold_ciks == 500
    assert s.edgar.bulk_stamps_enabled is False
    assert s.edgar.cover_page_forms == ["10-K", "10-Q", "20-F", "40-F"]


def test_edgar_fsn_first_year_default() -> None:
    """T11c (#216): one year before the 2016 price start."""
    assert _settings().edgar.fsn_first_year == 2015


def test_edgar_header_forms_defaults() -> None:
    """T11d's keys, added by T11c: registration forms, 8-K and the periodic
    forms; `header_first_year` follows `fsn_first_year` unless set."""
    s = _settings()
    assert s.edgar.header_forms == ["S-1", "F-1", "10-12B", "8-K", "10-K", "10-Q", "20-F", "40-F"]
    assert s.edgar.header_first_year is None
    assert s.edgar.header_start_year == 2015  # follows fsn_first_year
    s = Settings(_env_file=None, edgar={"fsn_first_year": 2019})
    assert s.edgar.header_start_year == 2019
    s = Settings(_env_file=None, edgar={"header_first_year": 2012})
    assert s.edgar.header_first_year == 2012
    assert s.edgar.header_start_year == 2012


@pytest.mark.parametrize("field", ["cover_page_forms", "header_forms"])
@pytest.mark.parametrize("value", [[], ["10-K", ""], [" ", "10-K"]])
def test_edgar_filing_form_lists_refuse_empty_or_blank_items(field: str, value: list[str]) -> None:
    with pytest.raises(ValidationError, match=field):
        Settings(_env_file=None, edgar={field: value})


def test_edgar_fsn_first_year_override() -> None:
    s = Settings(_env_file=None, edgar={"fsn_first_year": 2010})
    assert s.edgar.fsn_first_year == 2010


def test_edgar_statement_facts_defaults() -> None:
    """T77 (#660): the tag, form and unit lists are the spec amendment's
    defaults, in its precedence order; T78 (#1127) turned the switch on."""
    s = Settings(_env_file=None)
    assert s.edgar.statement_facts_enabled is True
    tags = s.edgar.statement_tags
    base = {
        "revenue": [
            "us-gaap:Revenues",
            "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            "us-gaap:SalesRevenueNet",
            "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
            "us-gaap:SalesRevenueGoodsNet",
            "us-gaap:SalesRevenueServicesNet",
        ],
        "revenue_financial": ["us-gaap:RevenuesNetOfInterestExpense"],
        "cost_of_revenue": [
            "us-gaap:CostOfRevenue",
            "us-gaap:CostOfGoodsAndServicesSold",
            "us-gaap:CostOfGoodsSold",
            "us-gaap:CostOfServices",
        ],
        "gross_profit": ["us-gaap:GrossProfit"],
        "total_assets": ["us-gaap:Assets"],
        "operating_cash_flow": [
            "us-gaap:NetCashProvidedByUsedInOperatingActivities",
            "us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
        ],
        "net_interest_income": ["us-gaap:InterestIncomeExpenseNet"],
        "noninterest_income": ["us-gaap:NoninterestIncome"],
    }
    assert {name: tags[name] for name in base} == base
    assert s.edgar.statement_forms == ["10-K", "10-Q", "10-K/A", "10-Q/A", "10-KT", "10-QT"]
    assert s.edgar.statement_units == ["USD"]


def test_edgar_filing_events_defaults() -> None:
    """T164e (#1358): the switch is off and the forms are 8-K and 8-K/A."""
    s = Settings(_env_file=None)
    assert s.edgar.filing_events_enabled is False
    assert s.edgar.event_forms == ["8-K", "8-K/A"]


def test_edgar_exchange_axis_listings_is_on_by_default_and_settable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1541 (T178): on since the owner's release `cover-listings-1541` (T181)."""
    assert Settings(_env_file=None).edgar.exchange_axis_listings is True
    monkeypatch.setenv("EDGAR__EXCHANGE_AXIS_LISTINGS", "false")
    assert Settings(_env_file=None).edgar.exchange_axis_listings is False


def test_edgar_cover_split_contexts_is_on_by_default_and_settable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1651: backed out in `cover-listings-1541` (T181), back on in the
    release `rederive-1682` (T198, cache versions 7)."""
    assert Settings(_env_file=None).edgar.cover_split_contexts is True
    monkeypatch.setenv("EDGAR__COVER_SPLIT_CONTEXTS", "false")
    assert Settings(_env_file=None).edgar.cover_split_contexts is False


def test_edgar_filename_listings_are_on_by_default_and_settable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1597 (T184h): on from the release `pre2019-listings-1597`, once the
    real-store run passed and open questions 22 to 24 were answered; the
    environment can still switch it off."""
    s = Settings(_env_file=None)
    assert s.edgar.filename_listings is True
    assert s.edgar.filename_listings_since == date(2015, 1, 1)
    assert s.edgar.filename_listing_forms == ["10-K", "10-KT"]
    assert s.edgar.filename_document_max_bytes == 4_000_000
    assert s.edgar.filename_listings_refused == []
    monkeypatch.setenv("EDGAR__FILENAME_LISTINGS", "false")
    assert Settings(_env_file=None).edgar.filename_listings is False
    monkeypatch.setenv("EDGAR__FILENAME_LISTINGS", "true")
    monkeypatch.setenv("EDGAR__FILENAME_LISTINGS_SINCE", "2013-06-30")
    monkeypatch.setenv("EDGAR__FILENAME_LISTING_FORMS", '["10-K"]')
    monkeypatch.setenv("EDGAR__FILENAME_DOCUMENT_MAX_BYTES", "1048576")
    monkeypatch.setenv("EDGAR__FILENAME_LISTINGS_REFUSED", '["0000320193:AAPL"]')
    s = Settings(_env_file=None)
    assert s.edgar.filename_listings is True
    assert s.edgar.filename_listings_since == date(2013, 6, 30)
    assert s.edgar.filename_listing_forms == ["10-K"]
    assert s.edgar.filename_document_max_bytes == 1_048_576
    assert s.edgar.filename_listings_refused == ["0000320193:AAPL"]


@pytest.mark.parametrize("forms", [[], [""], [" "]])
def test_edgar_filename_listing_forms_is_never_empty(forms: list[str]) -> None:
    """An empty list, or an empty form, would read no filing name at all."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, edgar={"filename_listing_forms": forms})


@pytest.mark.parametrize("max_bytes", [0, -1])
def test_edgar_filename_document_max_bytes_is_positive(max_bytes: int) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, edgar={"filename_document_max_bytes": max_bytes})


@pytest.mark.parametrize(
    "entry",
    [
        "0000320193",
        "aapl:AAPL",
        "0000320193:",
        "0000320193:AAPL:extra",
        "0000320193:aap l",
    ],
)
def test_edgar_filename_listings_refused_fails_closed_on_a_malformed_entry(entry: str) -> None:
    """Every entry is `CIK:TICKER` (#1597): a typo must refuse the config,
    never leave a live name derived silently."""
    with pytest.raises(ValidationError, match="not `CIK:TICKER`"):
        Settings(_env_file=None, edgar={"filename_listings_refused": [entry]})


def test_edgar_filename_listings_refused_accepts_a_class_share_ticker() -> None:
    s = Settings(
        _env_file=None, edgar={"filename_listings_refused": ["0001652044:GOOGL", "0001652044:GOOG"]}
    )
    assert s.edgar.filename_listings_refused == ["0001652044:GOOGL", "0001652044:GOOG"]


def test_edgar_title_fallback_is_on_by_default_and_reads_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T179 (#1541): the title fallback switch is on since the release (T181)."""
    assert Settings(_env_file=None).edgar.title_fallback is True
    monkeypatch.setenv("EDGAR__TITLE_FALLBACK", "false")
    assert Settings(_env_file=None).edgar.title_fallback is False


def test_edgar_filing_events_keys_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDGAR__FILING_EVENTS_ENABLED", "true")
    monkeypatch.setenv("EDGAR__EVENT_FORMS", '["8-K"]')
    s = Settings(_env_file=None)
    assert s.edgar.filing_events_enabled is True
    assert s.edgar.event_forms == ["8-K"]


@pytest.mark.parametrize("forms", [[], [""], [" "]])
def test_edgar_event_forms_is_never_empty(forms: list[str]) -> None:
    """An empty list, or an empty form, would store no event at all."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, edgar={"event_forms": forms})


def test_edgar_statement_tags_default_is_not_shared() -> None:
    """Mutating one instance's default lists never leaks into the next."""
    first = Settings(_env_file=None)
    first.edgar.statement_tags["revenue"].append("us-gaap:Other")
    assert "us-gaap:Other" not in Settings(_env_file=None).edgar.statement_tags["revenue"]


@pytest.mark.parametrize(
    "tag", ["Revenues", "us-gaap:", ":Revenues", "us-gaap:Revenues:Net", "us gaap:Revenues"]
)
def test_edgar_statement_tag_must_be_taxonomy_qualified(tag: str) -> None:
    with pytest.raises(ValidationError, match="taxonomy:tag"):
        Settings(_env_file=None, edgar={"statement_tags": {"revenue": [tag]}})


def test_edgar_statement_fact_units_default_is_eps_and_checked() -> None:
    """#2826: a key must name a fact in `statement_tags`; #3792: EPS by default."""
    assert set(Settings(_env_file=None).edgar.statement_fact_units) == {"eps_basic", "eps_diluted"}
    ok = Settings(_env_file=None, edgar={"statement_fact_units": {"revenue": ["USD", "EUR"]}})
    assert ok.edgar.statement_fact_units == {"revenue": ["USD", "EUR"]}
    with pytest.raises(ValidationError, match="not in statement_tags"):
        Settings(_env_file=None, edgar={"statement_fact_units": {"nonexistent": ["USD/shares"]}})
    with pytest.raises(ValidationError):
        Settings(_env_file=None, edgar={"statement_fact_units": {"revenue": []}})


def test_pre_2826_statement_facts_are_the_default_names() -> None:
    from tradepartner.config_edgar import PRE_2826_STATEMENT_FACTS

    assert set(PRE_2826_STATEMENT_FACTS) < set(Settings(_env_file=None).edgar.statement_tags)
    assert len(PRE_2826_STATEMENT_FACTS) == 8


def test_statement_tags_hold_the_frozen_and_debt_concepts() -> None:
    """#3792: operating income, cash, capex and the debt names are stored names,
    each one tag the concept itself; EPS reads `USD/shares`."""
    edgar = Settings(_env_file=None).edgar
    tags = edgar.statement_tags
    assert tags["operating_income"] == ["us-gaap:OperatingIncomeLoss"]
    assert tags["cash"] == ["us-gaap:CashAndCashEquivalentsAtCarryingValue"]
    # #4123: capex falls back to its parent total, never to a component
    assert tags["capex"] == [
        "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
        "us-gaap:PaymentsToAcquireProductiveAssets",
    ]
    # debt balances (#3808, owner 2026-12-03): the noncurrent tag, then (#4122) its
    # noncurrent parent total with finance leases; never the mixed one
    assert tags["long_term_debt"] == [
        "us-gaap:LongTermDebtNoncurrent",
        "us-gaap:LongTermDebtAndCapitalLeaseObligations",
    ]
    assert tags["long_term_debt_current"] == ["us-gaap:LongTermDebtCurrent"]
    assert "us-gaap:LongTermDebt" not in [t for ts in tags.values() for t in ts]
    assert not {"debt_current", "short_term_borrowings", "long_term_debt_noncurrent"} & set(tags)
    # a broader or narrower concept is never an alias (spec, "The names")
    assert tags["depreciation"] == ["us-gaap:DepreciationDepletionAndAmortization"]
    assert tags["depreciation_nonproduction"] == ["us-gaap:DepreciationAndAmortization"]
    assert tags["eps_basic"][0] == "us-gaap:EarningsPerShareBasic"
    assert edgar.statement_fact_units == {
        "eps_basic": ["USD/shares"],
        "eps_diluted": ["USD/shares"],
    }
    flat = [tag for name in tags for tag in tags[name] if name not in ("eps_basic", "eps_diluted")]
    assert len(flat) == len(set(flat)), "one tag feeds one name"


def test_edgar_statement_keys_override() -> None:
    s = Settings(
        _env_file=None,
        edgar={
            "statement_facts_enabled": True,
            "statement_tags": {"revenue": ["ifrs-full:Revenue"]},
            "statement_forms": ["10-K"],
            "statement_units": ["USD", "EUR"],
        },
    )
    assert s.edgar.statement_facts_enabled is True
    assert s.edgar.statement_tags == {"revenue": ["ifrs-full:Revenue"]}
    assert s.edgar.statement_forms == ["10-K"]
    assert s.edgar.statement_units == ["USD", "EUR"]
    assert s.edgar.statement_fact_units == {}  # the default EPS units follow the tags


@pytest.mark.parametrize(
    "edgar",
    [
        {"statement_tags": {}},
        {"statement_tags": {"revenue": []}},
        {"statement_forms": []},
        {"statement_units": []},
    ],
    ids=["tags-empty", "tag-list-empty", "forms-empty", "units-empty"],
)
def test_edgar_statement_lists_must_not_be_empty(edgar: dict[str, object]) -> None:
    """#1037: an empty list would silently read no statement facts at all."""
    with pytest.raises(ValidationError, match="at least 1"):
        Settings(_env_file=None, edgar=edgar)


def test_edgar_class_member_overrides_default_names_exactly_the_three_owner_cases() -> None:
    """#1169 (owner decision, option 3): DKS, TR and VMEO, nothing else."""
    assert Settings(_env_file=None).edgar.class_member_overrides == {
        "0001089063": "CommonClassA",
        "0000098677": "CommonClassA",
        "0001837686": "CommonClassA",
    }


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"1089063": "CommonClassA"}, "10-digit CIK"),
        ({"DKS": "CommonClassA"}, "10-digit CIK"),
        ({"0001089063": "ClassA"}, "CommonClass<A-Z>"),
        ({"0001089063": "us-gaap:CommonClassAMember"}, "CommonClass<A-Z>"),
        ({"0001089063": "CommonClassAB"}, "CommonClass<A-Z>"),
        ({"0001089063": "CommonClassa"}, "CommonClass<A-Z>"),
    ],
)
def test_edgar_class_member_overrides_refuse_malformed_entries(
    overrides: dict[str, str], match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        Settings(_env_file=None, edgar={"class_member_overrides": overrides})


def test_edgar_class_member_overrides_may_be_emptied() -> None:
    s = Settings(_env_file=None, edgar={"class_member_overrides": {}})
    assert s.edgar.class_member_overrides == {}


def test_edgar_class_member_link_is_on_with_four_dead_class_filings() -> None:
    """T190d: the link is on since the release `rederive-1682` (T198)."""
    edgar = Settings(_env_file=None).edgar
    assert edgar.class_member_link is True
    assert edgar.dead_class_filings == 4
    assert edgar.lettered_member_max_minor_share == 0.001
    off = Settings(_env_file=None, edgar={"class_member_link": False, "dead_class_filings": 2})
    assert (off.edgar.class_member_link, off.edgar.dead_class_filings) == (False, 2)


@pytest.mark.parametrize("count", [0, -1])
def test_edgar_dead_class_filings_refuses_less_than_one(count: int) -> None:
    with pytest.raises(ValidationError, match="dead_class_filings"):
        Settings(_env_file=None, edgar={"dead_class_filings": count})


@pytest.mark.parametrize("share", [0.0, -0.1, 1.0, 2.0])
def test_edgar_lettered_member_max_minor_share_is_a_fraction(share: float) -> None:
    with pytest.raises(ValidationError, match="lettered_member_max_minor_share"):
        Settings(_env_file=None, edgar={"lettered_member_max_minor_share": share})


def test_edgar_unknown_key_is_refused() -> None:
    """#1037: a mistyped nested key fails instead of being silently ignored."""
    with pytest.raises(ValidationError, match="statement_unit"):
        Settings(_env_file=None, edgar={"statement_unit": ["USD"]})


def test_edgar_unknown_env_key_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDGAR__REQUESTS_PER_SECONDS", "5")
    with pytest.raises(ValidationError, match="requests_per_seconds"):
        Settings(_env_file=None)


def test_edgar_unknown_dotenv_key_is_refused_without_echoing_its_value(
    tmp_path: Path,
) -> None:
    """#1037: a secret under a mistyped `EDGAR__` name in `.env` is refused by name,
    and its value never reaches the error text."""
    env_file = tmp_path / ".env"
    env_file.write_text("EDGAR__USER_AGENT=Owner owner-secret@example.com\n")
    with pytest.raises(ValidationError, match="user_agent") as excinfo:
        Settings(_env_file=env_file)
    assert "owner-secret" not in str(excinfo.value)


@pytest.mark.parametrize("field", ["REQUESTS_PER_SECOND", "RETRY_BACKOFF_CAP_SECONDS"])
@pytest.mark.parametrize("value", ["inf", "-inf", "nan"])
def test_edgar_refuses_non_finite_floats(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    """#1093: `inf` passed `gt=0`, so `requests_per_second=inf` meant no SEC throttle."""
    monkeypatch.setenv(f"EDGAR__{field}", value)
    with pytest.raises(ValidationError, match=field.lower()):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    ("model", "data"),
    [
        (EdgarConfig, {"user_agent": "MARKER-VALUE"}),
        (CostsConfig, {"per_side_bps": "MARKER-VALUE"}),
        (RiskConfig, {"max_orders_per_run": "MARKER-VALUE"}),
        (AlpacaConfig, {"symbols_per_request": "MARKER-VALUE"}),
    ],
    ids=["edgar-extra", "costs", "risk", "alpaca"],
)
def test_section_validated_on_its_own_hides_input_values(
    model: type[BaseModel], data: dict[str, object]
) -> None:
    """#1093: a section validated outside `Settings` (`CostsConfig` and `RiskConfig`
    in `execution/`) names the field and rule, never the value."""
    with pytest.raises(ValidationError) as excinfo:
        model.model_validate(data)
    assert "MARKER-VALUE" not in str(excinfo.value)


def _config_models() -> list[type[BaseModel]]:
    import tradepartner.config as config_module

    return [
        obj
        for obj in vars(config_module).values()
        if isinstance(obj, type) and issubclass(obj, BaseModel) and obj is not BaseModel
    ]


def test_no_config_validator_reads_a_secret_field() -> None:
    """#1093: custom validators format their value into their own message, which
    `hide_input_in_errors` does not hide; so none may validate a `SecretStr` field,
    and no model holding one has a `@model_validator` (its error carries the whole
    input). `Settings`' own checks run after construction and name env vars only.
    Not covered: a validator on a plain field reading a secret via `ValidationInfo.data`
    (reviewers read diffs for that)."""
    holders = {}
    for model in _config_models():
        secret_fields = {
            name for name, info in model.model_fields.items() if "SecretStr" in str(info.annotation)
        }
        decorators = model.__pydantic_decorators__
        for validator in decorators.field_validators.values():
            checked = set(validator.info.fields)
            reaches_secret = "*" in checked or secret_fields & checked
            assert not (secret_fields and reaches_secret), (model, validator)
        if secret_fields:
            holders[model] = secret_fields
            assert not decorators.model_validators, model
            for name in secret_fields:  # `Annotated[SecretStr, AfterValidator(...)]` too
                metadata = model.model_fields[name].metadata
                assert not [m for m in metadata if type(m).__name__.endswith("Validator")], name
    # Not vacuous: the secrets are found where they live.
    assert {"alpaca_api_secret", "sec_edgar_user_agent"} <= holders.get(Settings, set())


def test_render_validation_errors_shows_input_only_where_allowed() -> None:
    with pytest.raises(ValidationError) as excinfo:
        CostsConfig.model_validate({"per_side_bps": -1.0, "sensitivity_per_side_bps": [5.0, -2.0]})
    shown = render_validation_errors(excinfo.value, show_input=lambda _key: True)
    assert "per_side_bps = -1.0:" in shown
    assert "sensitivity_per_side_bps.1 = -2.0:" in shown
    hidden = render_validation_errors(excinfo.value, show_input=lambda _key: False)
    assert "-1.0" not in hidden and "-2.0" not in hidden


@pytest.mark.parametrize("value", ["10.5", "1e12"])
def test_edgar_requests_per_second_is_capped_at_secs_ceiling(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """#1108: a large finite rate would shrink `edgar_raw`'s interval toward 0."""
    monkeypatch.setenv("EDGAR__REQUESTS_PER_SECOND", value)
    with pytest.raises(ValidationError, match="requests_per_second"):
        Settings(_env_file=None)


def test_edgar_requests_per_second_accepts_secs_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDGAR__REQUESTS_PER_SECOND", "10")
    assert Settings(_env_file=None).edgar.requests_per_second == 10.0


def test_edgar_failure_policy_defaults() -> None:
    """T11h's keys: quarantine after 3 consecutive counted days, and
    `check_failures()`'s count floor and share ceiling."""
    s = Settings(_env_file=None)
    assert s.edgar.max_filing_failures == 3
    assert s.edgar.min_failed_filings == 5
    assert s.edgar.max_failed_filing_share == pytest.approx(0.01)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("index_first_year", 1992),
        ("index_settle_days", -1),
        ("unstampable_retry_days", -1),
        ("reconcile_recent_quarters", 0),
        ("bulk_stamp_threshold_ciks", 0),
        ("fsn_first_year", 2008),
        ("header_first_year", 1992),
        ("max_filing_failures", 0),
        ("min_failed_filings", 0),
        ("max_failed_filing_share", 0),
        ("max_failed_filing_share", 1.5),
    ],
)
def test_edgar_filing_source_keys_reject_nonsense(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, edgar={field: value})


def test_edgar_cache_dir_independent_of_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert Path(_settings().edgar.cache_dir).is_absolute()


@pytest.mark.parametrize(
    "field",
    [
        "requests_per_second",
        "retry_backoff_seconds",
        "request_timeout_seconds",
        "header_bytes",
        "max_retry_after_seconds",
        "retry_max_attempts",
        "retry_backoff_cap_seconds",
        "rate_limit_wait_seconds",
    ],
)
def test_edgar_thresholds_reject_zero(field: str) -> None:
    """Every `edgar.*` throttle/timeout/backoff threshold is `gt=0`: zero or
    negative would either hang or hot-loop `adapters.edgar_raw`."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, edgar={field: 0})


def test_master_defaults() -> None:
    s = _settings()
    assert s.master.transfer_window_sessions == 5
    assert s.master.issuer_forms == [
        "10-K",
        "10-Q",
        "8-K",
        "20-F",
        "40-F",
        "S-1",
        "F-1",
        "10-12B",
        "25",
        "25-NSE",
    ]
    assert s.master.static_columns == ["name", "ticker", "exchange"]


def test_master_keep_successors_defaults_empty() -> None:
    """#922: no owner-accepted successor is kept unless the owner lists it."""
    assert _settings().master.keep_successors == []


def test_master_keep_successors_reads_the_owner_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """The `.env` line the PR body gives the owner (MTCH, #828)."""
    monkeypatch.setenv("MASTER__KEEP_SUCCESSORS", '["0000891103@2020-08-10"]')
    assert _settings().master.keep_successors == ["0000891103@2020-08-10"]


@pytest.mark.parametrize(
    "entry",
    [
        "0000891103",  # a primary id, not a successor
        "0000891103:class-b",  # a class id, not a successor
        "MTCH",
        "891103@2020-08-10",  # CIK not ten digits
        "0000891103@2020-13-01",  # no such day
        "0000891103@2020-8-10",
        "0000891103@2020-08-10-x",
        " 0000891103@2020-08-10",
        "",
    ],
)
def test_master_keep_successors_fails_closed_on_a_malformed_id(entry: str) -> None:
    """#922: a malformed id refuses the config, never keeps nothing silently."""
    with pytest.raises(ValidationError, match="keep_successors"):
        Settings(_env_file=None, master={"keep_successors": [entry]})


def test_master_keep_successors_accepts_a_numbered_successor() -> None:
    """`store.master._successor` numbers a second successor of one day `-2`."""
    s = Settings(_env_file=None, master={"keep_successors": ["0000891103@2020-08-10-2"]})
    assert s.master.keep_successors == ["0000891103@2020-08-10-2"]


def test_master_chain_keys_default() -> None:
    """#821: no chain is derived, no successor is dismissed and the window and
    ratio bounds carry their decided defaults until the owner sets them."""
    master = _settings().master
    assert master.chains == []
    assert master.chains_dismissed == []
    assert master.chain_window_sessions == 65
    assert master.chain_max_price_ratio == 1.15


def test_master_chains_read_the_owner_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """The `.env` line the PR body gives the owner (BlackRock, #1615)."""
    monkeypatch.setenv(
        "MASTER__CHAINS",
        '["0002012383->0001769628:class-a@0001769628-24-000001"]',
    )
    assert _settings().master.chains == ["0002012383->0001769628:class-a@0001769628-24-000001"]


@pytest.mark.parametrize(
    "entry",
    [
        "0002012383-0001769628@0001769628-24-000001",  # no `->`
        "0002012383->0001769628",  # no accession
        "0002012383->0001769628@24-000001",  # accession not ten digits
        "0002012383->0001769628@0001769628-2024-000001",
        "0002012383->0002012383@0002012383-24-000001",  # same CIK
        "0002012383@2024-01-01->0001769628@0001769628-24-000001",  # a successor id
        "0002012383->0001769628@2020-08-10@0001769628-24-000001",  # keep_successors shape
        " 0002012383->0001769628@0001769628-24-000001",
        "",
    ],
)
def test_master_chains_fail_closed_on_a_malformed_entry(entry: str) -> None:
    """#821: a malformed entry refuses the config, never chains silently."""
    with pytest.raises(ValidationError, match=r"master\.chains"):
        Settings(_env_file=None, master={"chains": [entry]})


def test_master_chains_refuse_an_id_in_two_entries() -> None:
    """A chained successor's own later reorganisation waits for an amendment,
    so one id may appear in only one entry (#821)."""
    entries = [
        "0002012383->0001769628@0001769628-24-000001",
        "0001769628->0001111111@0001111111-25-000001",
    ]
    with pytest.raises(ValidationError, match=r"only one entry"):
        Settings(_env_file=None, master={"chains": entries})


def test_master_chains_dismissed_validates_ids() -> None:
    s = Settings(_env_file=None, master={"chains_dismissed": ["0001769628"]})
    assert s.master.chains_dismissed == ["0001769628"]
    with pytest.raises(ValidationError, match=r"chains_dismissed"):
        Settings(_env_file=None, master={"chains_dismissed": ["not an id"]})


def test_alpaca_accepted_relistings_defaults_empty() -> None:
    """#943: every span stays under the #847 stopped-line cut unless the owner lists it."""
    assert _settings().alpaca.accepted_relistings == []


def test_alpaca_accepted_relistings_reads_the_owner_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """The `.env` line the PR body gives the owner (MiMedx, #943)."""
    monkeypatch.setenv("ALPACA__ACCEPTED_RELISTINGS", '["0001376339"]')
    assert _settings().alpaca.accepted_relistings == ["0001376339"]


@pytest.mark.parametrize(
    "entry",
    ["0001376339", "0000314808:common-shares", "0000891103@2020-08-10", "0000891103@2020-08-10-2"],
)
def test_alpaca_accepted_relistings_takes_every_security_id_shape(entry: str) -> None:
    """A primary, a class and a successor id (#820) are all security ids."""
    s = Settings(_env_file=None, alpaca={"accepted_relistings": [entry]})
    assert s.alpaca.accepted_relistings == [entry]


@pytest.mark.parametrize(
    "entry",
    [
        "MDXG",  # a ticker, not a security id
        "1376339",  # CIK not ten digits
        " 0001376339",
        "0001376339 ",
        "0001376339:",
        "0001376339:Common Stock",
        "0001376339@2020-13-01",  # no such day
        "0001376339@2020-11-4",
        "BENCH:SPY",
        "",
    ],
)
def test_alpaca_accepted_relistings_fails_closed_on_a_malformed_id(entry: str) -> None:
    """#943: a malformed id refuses the config, never keeps nothing silently."""
    with pytest.raises(ValidationError, match="accepted_relistings"):
        Settings(_env_file=None, alpaca={"accepted_relistings": [entry]})


def test_alpaca_first_span_lead_defaults_on() -> None:
    """#974 (owner decision on #979): on by default; `false` is the kill switch."""
    assert _settings().alpaca.first_span_lead is True
    assert (
        Settings(_env_file=None, alpaca={"first_span_lead": False}).alpaca.first_span_lead is False
    )


def test_alpaca_first_span_lead_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALPACA__FIRST_SPAN_LEAD", "false")
    assert _settings().alpaca.first_span_lead is False


def test_benchmarks_default() -> None:
    assert _settings().benchmarks == ["SPY", "MTUM"]


def test_execution_fill_price_default_close() -> None:
    assert _settings().execution.fill_price == "close"


def test_execution_fill_price_rejects_invalid_value() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, execution={"fill_price": "colse"})


def test_universe_defaults() -> None:
    u = _settings().universe
    assert u.security_types == ["common"]
    assert u.exchanges == ["NYSE", "NASDAQ", "NYSE_AMERICAN", "TXSE"]
    assert u.min_price == 5
    assert u.liquidity_rule_enabled is True
    assert u.min_median_dollar_volume == 5_000_000
    assert u.liquidity_window == 20
    assert u.min_history_months == 12
    assert u.max_shares_age_days == 400
    assert u.top_n_by_cap == 1000


def test_sic_exclusion_defaults_to_none() -> None:
    """ADR 0006 amendment 2026-10-11 (#1540): no sector is excluded by default."""
    assert _settings().universe.exclude_sic_ranges == ()


@pytest.mark.parametrize(
    "raw", ["[[4900, 4999]]", "[[4900, 4949]]", "[[4900, 4999], [6000, 6099]]", "[[1, 2]]", "[]"]
)
def test_sic_exclusion_accepts_env_overrides(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("UNIVERSE__EXCLUDE_SIC_RANGES", raw)
    got = Settings(_env_file=None).universe.exclude_sic_ranges
    assert got == tuple(tuple(r) for r in json.loads(raw))


def test_sic_exclusion_refuses_a_reversed_range(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNIVERSE__EXCLUDE_SIC_RANGES", "[[2, 1]]")
    with pytest.raises(ValidationError, match="start > end"):
        Settings(_env_file=None)


def test_liquidity_rule_enabled_since_t3() -> None:
    """T3 (#84) turned it on: SIP history makes dollar volume a real measure."""
    assert _settings().universe.liquidity_rule_enabled is True


def test_alpaca_historical_feed_defaults_to_sip_and_rejects_others() -> None:
    assert _settings().alpaca.historical_feed == "sip"
    assert (
        Settings(_env_file=None, alpaca={"historical_feed": "iex"}).alpaca.historical_feed == "iex"
    )
    with pytest.raises(ValidationError):
        Settings(_env_file=None, alpaca={"historical_feed": "otc"})


def test_gap_defaults() -> None:
    s = _settings()
    assert s.gap.missing_tail_sessions == 5
    assert s.gap.count_share_threshold == pytest.approx(0.05)
    assert s.gap.stale_listing_sessions == 63


def test_adjust_defaults() -> None:
    assert _settings().adjust.max_prior_close_gap_sessions == 5


@pytest.mark.parametrize("value", [0, -1])
def test_adjust_max_prior_close_gap_sessions_rejects_non_positive(value: int) -> None:
    """Zero sessions would reject every prior close, even the session right
    before the ex-date, silently dropping every dividend (#72)."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, adjust={"max_prior_close_gap_sessions": value})


def test_secrets_default_to_none() -> None:
    s = _settings()
    assert s.alpaca_api_key is None
    assert s.alpaca_api_secret is None
    assert s.sec_edgar_user_agent is None


def test_secrets_absent_from_repr_and_str(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "sk-live-abc123")
    monkeypatch.setenv("ALPACA_API_SECRET", "sk-live-secret456")
    monkeypatch.setenv("SEC_EDGAR_USER_AGENT", "Jose Juarez jose@example.com")
    s = _settings()

    assert s.alpaca_api_key is not None
    assert s.alpaca_api_key.get_secret_value() == "sk-live-abc123"

    for blob in (repr(s), str(s)):
        assert "sk-live-abc123" not in blob
        assert "sk-live-secret456" not in blob
        assert "jose@example.com" not in blob


# --- .env resolution: anchored to the project root, not the CWD -----------


def test_env_file_anchored_to_project_root_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decoy `.env` in an unrelated CWD (e.g. `$HOME` for a launchd job)
    must never be picked up.
    """
    decoy_cwd = tmp_path / "home"
    decoy_cwd.mkdir()
    (decoy_cwd / ".env").write_text("ALPACA_API_KEY=decoy-should-not-load\n")
    # A stand-in project root, so the default path is exercised without the real `.env`:
    # the override that tests/conftest.py sets is removed here, and `config.__file__`
    # points under tmp_path, so the tripwire there never sees the real file (#3623).
    root = tmp_path / "project"
    (root / "src" / "tradepartner").mkdir(parents=True)
    (root / ".env").write_text("ALPACA_API_KEY=project-root-key\n")
    monkeypatch.setattr(config, "__file__", str(root / "src" / "tradepartner" / "config.py"))
    monkeypatch.delenv("TRADEPARTNER_ENV_FILE")
    monkeypatch.chdir(decoy_cwd)

    settings = Settings()

    assert settings.alpaca_api_key is not None
    assert settings.alpaca_api_key.get_secret_value() == "project-root-key"


def test_env_file_override_via_tradepartner_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_env = tmp_path / "custom.env"
    custom_env.write_text("ALPACA_API_KEY=custom-key-999\n")
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(custom_env))

    settings = Settings()

    assert settings.alpaca_api_key is not None
    assert settings.alpaca_api_key.get_secret_value() == "custom-key-999"


# --- Phase 3 keys (docs/specs/backtest.md "Config keys", T30) ---


def test_hypotheses_families_default() -> None:
    assert _settings().hypotheses.families == [
        "momentum",
        "oracle",
        "profitability",
        "combined",
        "filing_delay",
        "spinoff",
        "irrx",
        "external",
    ]


def test_hypotheses_family_outside_the_list_rejected() -> None:
    """Families are enumerated so N cannot be reset by renaming a family."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, hypotheses={"families": ["momentum", "value"]})


def test_strategy_defaults() -> None:
    s = _settings().strategy
    assert s.formation_months == 12
    assert s.skip_months == 1
    assert s.top_fraction == pytest.approx(0.10)
    assert s.weighting == "equal"
    assert s.signal_total_return is True
    assert s.hold_sessions == 1
    assert s.hold_target_names == 0
    assert s.rebalance_band == pytest.approx(0.0)


@pytest.mark.parametrize(
    "override",
    [
        {"weighting": "cap"},
        {"top_fraction": 0.0},
        {"top_fraction": 1.5},
        {"skip_months": -1},
        {"formation_months": 1, "skip_months": 1},
    ],
)
def test_strategy_rejects_invalid_values(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, strategy=override)


def test_strategy_weighting_literal_lists_hold() -> None:
    """ADR 0023 D3/`hold` (backtest spec amendment #1731, T209a): the key's value set."""
    assert set(get_args(StrategyConfig.model_fields["weighting"].annotation)) == {
        "equal",
        "hold",
    }


def test_strategy_loads_hold_and_a_non_zero_band() -> None:
    """T209b wires the engine, so `hold` and a non-zero band load (T209a refused them
    until then)."""
    assert StrategyConfig(weighting="hold").weighting == "hold"
    assert StrategyConfig(rebalance_band=0.05).rebalance_band == pytest.approx(0.05)
    assert StrategyConfig().weighting == "equal"
    assert StrategyConfig().rebalance_band == pytest.approx(0.0)


@pytest.mark.parametrize(
    "override",
    [
        {"hold_sessions": 0},
        {"hold_sessions": -1},
        {"hold_target_names": -1},
        {"rebalance_band": -0.01},
        {"rebalance_band": 1.0},
        {"rebalance_band": float("nan")},
    ],
)
def test_strategy_rejects_bad_hold_values(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        StrategyConfig(**override)  # type: ignore[arg-type]


def test_strategy_shock_keys_load_at_their_defaults() -> None:
    """T217 (backtest spec amendment #1820, items 1 and 2): rung 4's delay and rung 5's
    placebo keys load at the values that reproduce today's run."""
    for s in (_settings().strategy, StrategyConfig()):
        assert s.signal_delay_sessions == 0
        assert type(s.signal_delay_sessions) is int
        assert s.placebo == "none"
        assert s.placebo_seed == 0
        assert type(s.placebo_seed) is int
    assert set(get_args(StrategyConfig.model_fields["placebo"].annotation)) == {
        "none",
        "shuffle",
        "random_entry",
    }


@pytest.mark.parametrize(
    "override",
    [
        {"signal_delay_sessions": 1},
        {"signal_delay_sessions": 5},
        {"placebo": "shuffle"},
        {"placebo": "random_entry"},
        {"placebo_seed": 7},
        {"placebo": "shuffle", "placebo_seed": 7, "signal_delay_sessions": 1},
    ],
)
def test_strategy_loads_a_shock_once_t217c_wires_it(override: dict[str, object]) -> None:
    """T217c wires the engine, so its guard goes: a non-default delay, placebo or seed
    loads as given, through `StrategyConfig` and through `Settings.model_validate`, which
    registration goes through (T217 refused each until then)."""
    strategy = StrategyConfig(**override)  # type: ignore[arg-type]
    validated = Settings.model_validate({"strategy": override}).strategy
    for name, value in override.items():
        assert getattr(strategy, name) == value
        assert getattr(validated, name) == value


@pytest.mark.parametrize(
    "override",
    [
        {"signal_delay_sessions": -1},
        {"placebo_seed": -1},
        {"placebo": "bogus"},
    ],
)
def test_strategy_rejects_bad_shock_values(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        StrategyConfig(**override)  # type: ignore[arg-type]


def test_costs_defaults() -> None:
    c = _settings().costs
    assert c.per_side_bps == pytest.approx(15.0)
    assert c.commission_per_share == pytest.approx(0.0)
    assert c.commission_per_order == pytest.approx(0.0)
    assert c.sensitivity_per_side_bps == [0.0, 30.0, 60.0, 100.0]


def test_costs_negative_sensitivity_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, costs={"sensitivity_per_side_bps": [0, -5, 30]})


@pytest.mark.parametrize("field", ["per_side_bps", "commission_per_share", "commission_per_order"])
def test_costs_negative_component_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, costs={field: -1})


def test_holdout_null_by_default() -> None:
    """No defaults: every hypothesis file names both dates (spec open question 2)."""
    h = _settings().holdout
    assert h.start is None
    assert h.end is None


def test_holdout_end_before_start_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            holdout={"start": date(2024, 1, 1), "end": date(2023, 12, 31)},
        )


def test_holdout_accepts_ordered_window() -> None:
    s = Settings(_env_file=None, holdout={"start": date(2024, 1, 1), "end": date(2026, 9, 30)})
    assert s.holdout.start == date(2024, 1, 1)
    assert s.holdout.end == date(2026, 9, 30)


def test_backtest_defaults() -> None:
    b = _settings().backtest
    assert b.initial_capital == pytest.approx(100_000.0)
    assert b.cash_rate == pytest.approx(0.0)
    assert b.delisting_exit == "last_close"
    assert b.stale_exit_sessions == 5


def test_cash_rate_accepts_the_store_marker() -> None:
    """`backtest.cash_rate = store` accrues the store's rf series (amendment #1731, T209a)."""
    assert Settings(_env_file=None, backtest={"cash_rate": "store"}).backtest.cash_rate == "store"
    assert Settings(_env_file=None, backtest={"cash_rate": 0.0}).backtest.cash_rate == 0.0


@pytest.mark.parametrize("rate", [0.05, -0.01, 1.0])
def test_cash_rate_refuses_a_numeric_non_zero_rate(rate: float) -> None:
    """A made-up rate is not a point-in-time fact; only 0.0 or `store` load."""
    with pytest.raises(ValidationError, match="cash_rate"):
        Settings(_env_file=None, backtest={"cash_rate": rate})


@pytest.mark.parametrize(
    "override",
    [
        {"initial_capital": 0},
        {"delisting_exit": "zero"},
        {"stale_exit_sessions": 0},
    ],
)
def test_backtest_rejects_invalid_values(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, backtest=override)


def test_metrics_defaults() -> None:
    m = _settings().metrics
    assert m.risk_free_rate == pytest.approx(0.0)
    assert m.red_flag_excess_cagr_pp == pytest.approx(3.0)


def test_metrics_risk_free_keys_default_to_store_dtb3_discount() -> None:
    """Backtest spec amendment #1498 (T170b); the live source flipped to `store` in T170d."""
    m = _settings().metrics
    assert (m.risk_free_source, m.risk_free_series, m.risk_free_basis) == (
        "store",
        "DTB3",
        "discount",
    )


@pytest.mark.parametrize(
    "override",
    [{"risk_free_source": "fred"}, {"risk_free_basis": "bond"}],
)
def test_metrics_risk_free_keys_reject_other_values(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, metrics=override)


def test_metrics_has_no_periods_per_year() -> None:
    """`MONTHS_PER_YEAR = 12` is a derived constant (ADR 0006), not a key."""
    assert "periods_per_year" not in type(_settings().metrics).model_fields


def test_env_example_names_no_holdout_key() -> None:
    """`holdout.*` is never listed in `.env.example` (spec, Config keys)."""
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    assert "HOLDOUT__" not in env_example.read_text(encoding="utf-8").upper()


# --- Strategy lab: `schedule` and `lab` sections (docs/specs/strategy-lab.md, T93) ---


def test_env_example_names_schedule_and_lab_keys() -> None:
    """`.env.example` gains the `schedule.*` and `lab.*` lines (spec, Config keys)."""
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    text = env_example.read_text(encoding="utf-8").upper()
    assert "SCHEDULE__" in text
    assert "LAB__" in text


def test_schedule_defaults() -> None:
    s = _settings().schedule
    assert s.rebalance_cadence == "month_end"
    assert s.signal_anchor == "month_end"


@pytest.mark.parametrize(
    "override",
    [
        {"rebalance_cadence": "quarterly"},
        {"signal_anchor": "weekly"},
    ],
)
def test_schedule_rejects_invalid_values(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, schedule=override)


def test_lab_defaults() -> None:
    lab = _settings().lab
    assert lab.sweepable_keys == [
        "strategy.formation_months",
        "strategy.skip_months",
        "strategy.top_fraction",
        "strategy.weighting",
        "strategy.signal_total_return",
        "strategy.turnover_top_fraction",
        "strategy.hold_top_fraction",
        "schedule.rebalance_cadence",
        "schedule.signal_anchor",
    ]
    assert lab.max_variants_per_sweep == 100
    assert lab.max_promotions_per_sweep == 1
    assert lab.max_family_promotions == 2
    assert lab.promotion_min_dsr_excess == pytest.approx(0.5)
    assert lab.min_sharpe_variance_annual == pytest.approx(0.04)
    assert lab.max_failures_per_variant == 2
    assert lab.max_family_holdout_spends == 3
    assert lab.sweep_time_budget_minutes == pytest.approx(480.0)
    assert lab.sweep_detail_level == "summary"
    assert lab.axis_lattice == {"strategy.top_fraction": 0.01}
    assert lab.quiet_intervals == [("16:00", "21:00")]
    assert lab.quiet_weekdays == [0, 1, 2, 3, 4]
    assert lab.quiet_timezone == "America/New_York"
    assert lab.paper_run_lead_minutes == 30
    assert lab.registry_size_warn_gb == pytest.approx(20.0)
    assert lab.registry_size_refuse_gb == pytest.approx(50.0)
    assert lab.seconds_per_variant_default == {
        "month_end": 1.0,
        "week_end": 4.0,
        "daily": 20.0,
    }


def test_forbidden_axis_prefixes_pinned() -> None:
    """Pinned by value (strategy-lab spec req 1)."""
    assert FORBIDDEN_AXIS_PREFIXES == (
        "costs.",
        "universe.",
        "holdout.",
        "gap.",
        "adjust.",
        "master.",
        "metrics.",
        "backtest.",
        "benchmarks",
        "alpaca.",
        "execution.",
    )


def test_allowed_axis_prefixes_pinned() -> None:
    """Pinned by value (Amendment 2026-10-05 (#952, owner): allow-listed to
    `strategy.*` and `schedule.*`, closing #955's `risk.*`/`paper.*`/`alerts.*` gap)."""
    assert ALLOWED_AXIS_PREFIXES == ("strategy.", "schedule.")


@pytest.mark.parametrize("prefix", FORBIDDEN_AXIS_PREFIXES)
def test_sweepable_keys_entry_under_a_forbidden_prefix_rejected(prefix: str) -> None:
    key = prefix if prefix.endswith(".") else f"{prefix}."
    with pytest.raises(ValueError, match="forbidden prefix"):
        Settings(_env_file=None, lab={"sweepable_keys": [f"{key}bogus"], "axis_lattice": {}})


@pytest.mark.parametrize(
    "key",
    [
        "risk.max_drawdown",
        "paper.tracking_k",
        "alerts.delivery_timeout_seconds",
        "lab.max_variants_per_sweep",
        "store.path",
    ],
)
def test_sweepable_keys_entry_outside_the_allowed_prefixes_rejected(key: str) -> None:
    """#955: a deny-list alone let `risk.*`, `paper.*` and `alerts.*` through; the
    allow-list (Amendment 2026-10-05 (#952, owner)) refuses any section but
    `strategy.*`/`schedule.*`, whether or not `Settings` actually has the key."""
    with pytest.raises(ValueError, match="not under an allowed prefix"):
        Settings(_env_file=None, lab={"sweepable_keys": [key], "axis_lattice": {}})


def test_sweepable_keys_entry_settings_lacks_rejected() -> None:
    with pytest.raises(ValueError, match="names a key Settings lacks"):
        Settings(
            _env_file=None,
            lab={"sweepable_keys": ["strategy.not_a_real_key"], "axis_lattice": {}},
        )


def test_sweepable_keys_entry_unknown_field_in_an_allowed_section_rejected() -> None:
    """A key under an allowed prefix but naming no real field still fails the
    `Settings`-existence check, reached only once it clears `ALLOWED_AXIS_PREFIXES`."""
    with pytest.raises(ValueError, match="names a key Settings lacks"):
        Settings(
            _env_file=None,
            lab={"sweepable_keys": ["schedule.not_a_real_field"], "axis_lattice": {}},
        )


@pytest.mark.parametrize(
    "bare_key",
    ["universe", "costs", "holdout", "alpaca_api_key", "not_a_section"],
)
def test_sweepable_keys_entry_without_a_dot_rejected(bare_key: str) -> None:
    """A bare top-level name is refused, under `ALLOWED_AXIS_PREFIXES` (Amendment
    2026-10-05 (#952, owner)): `universe`/`costs`/`holdout` name a whole section and
    `alpaca_api_key` a secret scalar, and none is one `strategy.*`/`schedule.*`-shaped
    field a grid can vary. `_settings_has_key` on its own also refuses a bare name
    outright (closing the gap where it slipped past the old `FORBIDDEN_AXIS_PREFIXES`
    `startswith` check, since a bare name never matches a dotted prefix; #952 reviewer
    findings), exercised directly below."""
    with pytest.raises(ValueError, match="not under an allowed prefix"):
        Settings(_env_file=None, lab={"sweepable_keys": [bare_key], "axis_lattice": {}})


@pytest.mark.parametrize(
    "key",
    ["universe", "costs", "alpaca_api_key", "not_a_section", "strategy", "strategy."],
)
def test_settings_has_key_refuses_every_bare_or_dotless_name(key: str) -> None:
    """Unit test on `_settings_has_key` itself, independent of the allow-list: it
    requires a non-empty `section.field` shape, so a bare name or a trailing-dot-only
    string is never treated as a real key, whether or not `Settings` has a field or a
    section by that name."""
    assert _settings_has_key(key) is False


def test_settings_has_key_accepts_a_real_dotted_field() -> None:
    assert _settings_has_key("strategy.formation_months") is True
    assert _settings_has_key("schedule.rebalance_cadence") is True
    assert _settings_has_key("strategy.not_a_real_field") is False
    assert _settings_has_key("not_a_section.key") is False


def test_sweepable_keys_entry_bare_exact_forbidden_name_rejected() -> None:
    """`benchmarks` (no trailing dot: the one `FORBIDDEN_AXIS_PREFIXES` entry that is
    an exact field name, not a prefix) is still refused, by the prefix check itself."""
    with pytest.raises(ValueError, match="forbidden prefix"):
        Settings(_env_file=None, lab={"sweepable_keys": ["benchmarks"], "axis_lattice": {}})


# --- `profitability` family (backtest spec amendment #720, accepted 2026-10-06; T85) ---


def test_profitability_is_a_root_family() -> None:
    assert "profitability" in get_args(HypothesisFamily)
    assert FAMILY_PARENTS["profitability"] is None


def test_profitability_defaults() -> None:
    p = _settings().profitability
    assert p.basis == "gross"
    assert p.annual_period_days == (350, 380)
    assert p.max_fact_age_days == 548
    assert p.exclude_sic_ranges == ((6000, 6999),)
    assert p.include_derived is True
    assert p.top_fraction == pytest.approx(0.10)
    assert p.weighting == "equal"


def test_profitability_basis_is_gross_only() -> None:
    """`cash` joins the literal only when its pre-declared variant registers."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, profitability={"basis": "cash"})


@pytest.mark.parametrize(
    "override",
    [
        {"unknown_key": 1},
        {"top_fraction": float("nan")},
        {"top_fraction": float("inf")},
        {"top_fraction": 0.0},
        {"top_fraction": 1.5},
        {"weighting": "cap"},
        {"max_fact_age_days": 0},
        {"annual_period_days": [380, 350]},
        {"annual_period_days": [0, 380]},
        {"exclude_sic_ranges": [[6999, 6000]]},
    ],
)
def test_profitability_rejects_invalid_values(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, profitability=override)


def test_profitability_keys_are_not_sweepable_by_default() -> None:
    """`lab.sweepable_keys` is unchanged by T85 (spec open question 12 is a later,
    reviewed config change)."""
    assert not any(k.startswith("profitability.") for k in _settings().lab.sweepable_keys)


def test_env_example_names_profitability_keys() -> None:
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    text = env_example.read_text(encoding="utf-8")
    for name in Settings.model_fields["profitability"].annotation.model_fields:  # type: ignore[union-attr]
        assert f"PROFITABILITY__{name.upper()}=" in text, name


def test_every_non_oracle_family_has_a_family_parents_entry() -> None:
    """Every family in `HypothesisFamily` except `oracle` needs a lineage entry
    (strategy-lab spec open question 11)."""
    non_oracle = {family for family in get_args(HypothesisFamily) if family != "oracle"}
    assert non_oracle <= set(FAMILY_PARENTS)
    assert FAMILY_PARENTS["momentum"] is None


# --- The family registry (ADR 0014 point 2, T128) ---


def test_hypothesis_family_literal_equals_the_registry_keys() -> None:
    """The `HypothesisFamily` `Literal` and `FAMILIES` must enumerate the same names:
    the literal stays explicit for mypy strict, and a test pins the equality."""
    assert tuple(get_args(HypothesisFamily)) == tuple(FAMILIES)


def test_family_parents_derives_without_oracle_at_today_s_values() -> None:
    assert FAMILY_PARENTS == {
        "momentum": None,
        "profitability": None,
        "combined": "momentum",
        "filing_delay": None,
        "spinoff": None,
        "irrx": None,
        "external": None,
    }


def test_family_signal_sections_derives_without_oracle_at_today_s_values() -> None:
    assert FAMILY_SIGNAL_SECTIONS == {
        "momentum": "strategy",
        "profitability": "profitability",
        "combined": "combined",
        "irrx": "irrx",
        "external": "external",
    }


def test_engine_families_derives_at_today_s_value() -> None:
    assert ENGINE_FAMILIES == ("momentum", "oracle", "profitability", "combined", "external")


def test_paper_families_derives_at_today_s_value() -> None:
    assert PAPER_FAMILIES == ("momentum", "oracle", "profitability", "combined")


def test_default_sweepable_keys_derives_at_today_s_value() -> None:
    assert _DEFAULT_SWEEPABLE_KEYS == (
        "strategy.formation_months",
        "strategy.skip_months",
        "strategy.top_fraction",
        "strategy.weighting",
        "strategy.signal_total_return",
        "strategy.turnover_top_fraction",
        "strategy.hold_top_fraction",
        "schedule.rebalance_cadence",
        "schedule.signal_anchor",
    )


def test_allowed_axis_prefixes_derives_at_today_s_value() -> None:
    assert ALLOWED_AXIS_PREFIXES == ("strategy.", "schedule.")


def test_momentum_family_spec() -> None:
    spec = FAMILIES["momentum"]
    assert spec.sections == ("strategy",)
    assert spec.params_model is StrategyConfig
    assert spec.parent is None
    assert spec.engine_ready is True
    assert spec.paper_ready is True
    # B10's screen (#1358): its reason and counts, reported only below 1.0.
    assert spec.exclusion_reasons == ("no_history", "no_turnover", "no_t0_bar")
    assert spec.count_names == (
        "n_excluded_no_history",
        "n_screened",
        "n_excluded_no_turnover",
        "n_retained",
    )
    assert spec.benchmark == "MTUM"
    assert spec.sweepable_keys == (
        "strategy.formation_months",
        "strategy.skip_months",
        "strategy.top_fraction",
        "strategy.weighting",
        "strategy.signal_total_return",
        "strategy.turnover_top_fraction",
        "strategy.hold_top_fraction",
    )


def test_turnover_top_fraction_defaults_to_no_screen() -> None:
    """B10's key (backtest spec amendment #1358): 1.0 by default, in (0, 1]."""
    assert StrategyConfig().turnover_top_fraction == 1.0
    assert StrategyConfig(turnover_top_fraction=0.2).turnover_top_fraction == 0.2
    for bad in (0, 1.5, -0.1):
        with pytest.raises(ValidationError):
            StrategyConfig(turnover_top_fraction=bad)


def test_oracle_family_spec_reads_momentum_s_section() -> None:
    """`oracle` is a test-only entry that reads momentum's `strategy` section."""
    spec = FAMILIES["oracle"]
    assert spec.sections == ("strategy",)
    assert spec.params_model is StrategyConfig
    assert spec.engine_ready is True
    assert spec.paper_ready is True
    assert spec.sweepable_keys == ()


def test_profitability_family_spec() -> None:
    spec = FAMILIES["profitability"]
    assert spec.sections == ("profitability",)
    assert spec.params_model is ProfitabilityConfig
    assert spec.parent is None
    assert spec.engine_ready is True
    assert spec.paper_ready is True
    assert spec.exclusion_reasons == (
        "sector",
        "no_facts",
        "stale_facts",
        "malformed",
        "no_t0_bar",
    )
    assert spec.count_names == (
        "n_ranked",
        "n_excluded_no_facts",
        "n_excluded_stale_facts",
        "n_excluded_sector",
        "n_excluded_malformed",
        "n_derived",
    )
    assert spec.benchmark == "MTUM"
    assert spec.sweepable_keys == ()


# --- The `combined` family (hypothesis backlog B4; ADR 0014 point 6, T130) -----


def test_combined_is_a_child_of_momentum() -> None:
    """Owner decision 2026-10-06 on #1074 (ADR 0014 open question 2)."""
    assert "combined" in get_args(HypothesisFamily)
    assert FAMILY_PARENTS["combined"] == "momentum"


def test_combined_defaults() -> None:
    c = _settings().combined
    assert c.top_fraction == pytest.approx(0.10)
    assert c.weighting == "equal"


@pytest.mark.parametrize(
    "override",
    [
        {"unknown_key": 1},
        {"top_fraction": float("nan")},
        {"top_fraction": float("inf")},
        {"top_fraction": 0.0},
        {"top_fraction": 1.5},
        {"weighting": "cap"},
    ],
)
def test_combined_rejects_invalid_values(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, combined=override)


def test_combined_keys_are_not_sweepable_by_default() -> None:
    assert not any(k.startswith("combined.") for k in _settings().lab.sweepable_keys)


def test_env_example_names_combined_keys() -> None:
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    text = env_example.read_text(encoding="utf-8")
    for name in Settings.model_fields["combined"].annotation.model_fields:  # type: ignore[union-attr]
        assert f"COMBINED__{name.upper()}=" in text, name


def test_combined_family_spec() -> None:
    spec = FAMILIES["combined"]
    assert spec.sections == ("combined", "strategy", "profitability")
    assert spec.params_model is CombinedConfig
    assert spec.parent == "momentum"
    assert spec.engine_ready is True
    assert spec.paper_ready is True
    assert spec.exclusion_reasons == (
        "no_history",
        "sector",
        "no_facts",
        "stale_facts",
        "malformed",
        "one_signal_only",
        "no_t0_bar",
    )
    assert spec.count_names == (
        "n_excluded_no_history",
        "n_ranked",
        "n_excluded_no_facts",
        "n_excluded_stale_facts",
        "n_excluded_sector",
        "n_excluded_malformed",
        "n_derived",
        "n_combined",
    )
    assert spec.benchmark == "MTUM"
    assert spec.sweepable_keys == ()


@pytest.mark.parametrize(
    "timezone",
    ["America/New_York", "UTC", "Europe/London"],
)
def test_quiet_timezone_accepts_valid_iana_zones(timezone: str) -> None:
    settings = Settings(_env_file=None, lab={"quiet_timezone": timezone})
    assert settings.lab.quiet_timezone == timezone


@pytest.mark.parametrize("timezone", ["Not/AZone", "EST5EDT9", ""])
def test_quiet_timezone_rejects_an_invalid_iana_zone(timezone: str) -> None:
    with pytest.raises(ValidationError, match="not a valid IANA timezone"):
        Settings(_env_file=None, lab={"quiet_timezone": timezone})


def test_axis_lattice_key_outside_sweepable_keys_rejected() -> None:
    with pytest.raises(ValidationError, match=r"not in lab\.sweepable_keys"):
        Settings(
            _env_file=None,
            lab={
                "sweepable_keys": ["strategy.top_fraction"],
                "axis_lattice": {"strategy.formation_months": 1.0},
            },
        )


def test_axis_lattice_key_within_sweepable_keys_accepted() -> None:
    settings = Settings(
        _env_file=None,
        lab={
            "sweepable_keys": ["strategy.top_fraction", "strategy.formation_months"],
            "axis_lattice": {"strategy.top_fraction": 0.01, "strategy.formation_months": 1.0},
        },
    )
    assert settings.lab.axis_lattice == {
        "strategy.top_fraction": 0.01,
        "strategy.formation_months": 1.0,
    }


@pytest.mark.parametrize("weekday", [-1, 7])
def test_quiet_weekdays_out_of_range_rejected(weekday: int) -> None:
    with pytest.raises(ValidationError, match="0-6"):
        Settings(_env_file=None, lab={"quiet_weekdays": [weekday]})


def test_seconds_per_variant_default_missing_a_cadence_rejected() -> None:
    with pytest.raises(ValidationError, match="missing an entry"):
        Settings(_env_file=None, lab={"seconds_per_variant_default": {"month_end": 1.0}})


@pytest.mark.parametrize(
    "value",
    [
        [("16:00", "21:00")],
        [("09:00", "17:00")],
        [("00:00", "23:59")],
        [("09:00", "12:00"), ("13:00", "17:00")],
    ],
    ids=["default", "business-hours", "full-day", "two-intervals"],
)
def test_quiet_intervals_accepts_valid_lists(value: list[tuple[str, str]]) -> None:
    settings = Settings(_env_file=None, lab={"quiet_intervals": value})
    assert settings.lab.quiet_intervals == value


@pytest.mark.parametrize(
    "value",
    [
        [("1600", "21:00")],
        [("4:00", "21:00")],
        [("24:00", "21:00")],
        [("16:00", "16:60")],
    ],
    ids=["no-colon", "one-digit-hour", "24-hour", "60-minutes"],
)
def test_quiet_intervals_rejects_non_hh_mm_times(value: list[tuple[str, str]]) -> None:
    with pytest.raises(ValidationError, match="is not HH:MM"):
        Settings(_env_file=None, lab={"quiet_intervals": value})


@pytest.mark.parametrize(
    "value",
    [
        [("16:00", "16:00")],
        [("21:00", "16:00")],
    ],
    ids=["equal", "end-before-start"],
)
def test_quiet_intervals_rejects_end_not_after_start(value: list[tuple[str, str]]) -> None:
    with pytest.raises(ValidationError, match="must end after it starts"):
        Settings(_env_file=None, lab={"quiet_intervals": value})


def test_quiet_intervals_rejects_non_hh_mm_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LAB__QUIET_INTERVALS", '[["1600", "21:00"]]')
    with pytest.raises(ValidationError, match="is not HH:MM"):
        Settings(_env_file=None)


def test_quiet_intervals_rejects_equal_pair_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LAB__QUIET_INTERVALS", '[["16:00", "16:00"]]')
    with pytest.raises(ValidationError, match="must end after it starts"):
        Settings(_env_file=None)


@pytest.mark.parametrize("level", [float("nan"), float("inf")])
def test_costs_non_finite_sensitivity_rejected(level: float) -> None:
    """A NaN level would silently turn that level's results into NaN."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, costs={"sensitivity_per_side_bps": [0, level]})


@pytest.mark.parametrize("field", ["per_side_bps", "commission_per_share", "commission_per_order"])
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_costs_non_finite_component_rejected(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, costs={field: value})


@pytest.mark.parametrize("families", [[], ["momentum", "momentum"]])
def test_hypotheses_families_empty_or_duplicate_rejected(families: list[str]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, hypotheses={"families": families})


@pytest.mark.parametrize(
    ("section", "override"),
    [
        ("hypotheses", {"familes": ["momentum"]}),
        ("strategy", {"top_fracton": 0.2}),
        ("costs", {"per_side_bp": 0}),
        ("holdout", {"stat": "2024-01-01"}),
        ("backtest", {"initial_capitol": 1.0}),
        ("metrics", {"red_flag": 1.0}),
        ("schedule", {"rebalance_cadenc": "month_end"}),
        ("lab", {"max_variants_per_swee": 10}),
    ],
)
def test_phase3_sections_reject_unknown_keys(section: str, override: dict[str, object]) -> None:
    """A typo in a pinned key must fail, not fall back to the default (spec req 10)."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{section: override})


@pytest.mark.parametrize(
    ("section", "override"),
    [
        ("metrics", {"red_flag_excess_cagr_pp": -1.0}),
        ("metrics", {"red_flag_excess_cagr_pp": float("nan")}),
        ("metrics", {"risk_free_rate": float("nan")}),
        ("backtest", {"cash_rate": float("inf")}),
        ("backtest", {"initial_capital": float("inf")}),
        ("strategy", {"top_fraction": float("nan")}),
    ],
)
def test_phase3_rates_and_thresholds_reject_bad_values(
    section: str, override: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{section: override})


def test_misspelt_phase3_env_var_fails_loudly_naming_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`COSTS__PER_SIDE_BP` (typo) must fail closed with the key in the error, not load
    the 15 bp default. Loading `Settings` then fails for every job, secrets included,
    so the message has to point straight at the bad key."""
    monkeypatch.setenv("COSTS__PER_SIDE_BP", "0")
    with pytest.raises(ValidationError, match="per_side_bp"):
        Settings(_env_file=None)


# --- Phase 4 keys (docs/specs/paper-trading.md "Config keys", ADR 0010 point 1, T47) ---


def test_alpaca_paper_guarded_default_true() -> None:
    """`alpaca.paper` is guarded: Phase 6 changes it by ADR, never by config."""
    assert _settings().alpaca.paper is True


def test_alpaca_paper_rejects_false_in_code() -> None:
    with pytest.raises(ValidationError, match="guarded setting"):
        Settings(_env_file=None, alpaca={"paper": False})


def test_alpaca_paper_rejects_false_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALPACA__PAPER", "false")
    with pytest.raises(ValidationError, match="guarded setting"):
        Settings(_env_file=None)


def test_alpaca_paper_cannot_be_assigned_after_construction() -> None:
    """The guard runs at construction, so the section is frozen: no later assignment can
    point the order path at the live endpoint (safety-reviewer on T47)."""
    s = _settings()
    with pytest.raises(ValidationError):
        s.alpaca.paper = False  # type: ignore[misc]
    assert s.alpaca.paper is True


def test_alpaca_rejects_unknown_keys() -> None:
    """A misspelt broker fact must fail loudly, not leave the real one unset."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, alpaca={"quantity_decimal": 4})


def test_alpaca_trading_defaults() -> None:
    a = _settings().alpaca
    assert a.trading_requests_per_minute == pytest.approx(150.0)
    assert a.trading_request_timeout_seconds == pytest.approx(30.0)
    assert a.trading_max_retries == 3
    assert a.trading_retry_backoff_seconds == pytest.approx(1.0)
    assert a.trading_retry_backoff_max_seconds == pytest.approx(8.0)
    # Broker facts the recording task (T48b) set: 9 decimals, accepted and filled
    # on paper (tests/fixtures/alpaca/paper/buy_fractional.json, flatten.json);
    # 128 characters, Alpaca's documented `client_order_id` limit.
    assert a.quantity_decimals == 9
    assert a.client_order_id_max_length == 128


PAPER_FIXTURES = Path(__file__).parent / "fixtures" / "alpaca" / "paper"


def test_quantity_decimals_matches_the_recorded_paper_fills() -> None:
    """The default precision is the finest quantity paper filled (T48b's
    recording): every fill fits it, and at least one fill needs all of it."""
    fills = json.loads((PAPER_FIXTURES / "fill_activities.json").read_text())
    places = [
        -Decimal(f["qty"]).normalize().as_tuple().exponent
        for f in fills
        if f["activity_type"] == "FILL"
    ]
    assert max(places) == _settings().alpaca.quantity_decimals


def test_alpaca_data_request_timeout_default_and_bounds() -> None:
    """#3622: the market-data clients' per-request timeout defaults to 30 s and is positive."""
    assert _settings().alpaca.data_request_timeout_seconds == pytest.approx(30.0)
    for bad in (0, -1.0):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, alpaca={"data_request_timeout_seconds": bad})


def test_alpaca_broker_facts_may_still_be_unset() -> None:
    """`None` stays valid, so the adapter's refusal to construct without the
    recorded facts (T48c) can still be exercised."""
    a = Settings(
        _env_file=None, alpaca={"quantity_decimals": None, "client_order_id_max_length": None}
    ).alpaca
    assert a.quantity_decimals is None
    assert a.client_order_id_max_length is None


@pytest.mark.parametrize(
    "override",
    [
        {"trading_requests_per_minute": 0},
        {"trading_request_timeout_seconds": 0},
        {"trading_max_retries": -1},
        {"trading_retry_backoff_seconds": 0},
        {"trading_retry_backoff_max_seconds": 0},
        {"trading_retry_backoff_seconds": float("inf")},
        {"trading_retry_backoff_max_seconds": float("inf")},
        {"quantity_decimals": -1},
        {"client_order_id_max_length": 0},
        {"trading_request_timeout_seconds": float("inf")},
        {"trading_requests_per_minute": float("inf")},
    ],
)
def test_alpaca_trading_keys_reject_nonsense(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, alpaca=override)


def test_risk_defaults_match_adr_0010() -> None:
    r = _settings().risk
    assert r.max_position_weight == pytest.approx(0.05)
    assert r.max_order_notional_fraction == pytest.approx(0.05)
    assert r.max_gross_exposure == pytest.approx(1.0)
    assert r.max_orders_per_run == 250
    assert r.max_skips_per_run == 10
    assert r.max_rejections_per_run == 5
    assert r.max_drawdown == pytest.approx(0.30)
    assert r.min_order_notional == pytest.approx(1.0)
    assert r.whole_share_price_buffer == pytest.approx(0.02)
    assert r.max_unspent_cash_fraction == pytest.approx(0.05)
    assert r.max_fill_lag_sessions == 1
    assert r.clock_max_sessions_late == 1
    assert r.max_broker_clock_skew_seconds == pytest.approx(60.0)
    assert r.reconcile_quantity_tolerance == pytest.approx(1e-6)
    # ADR 0010 amendment 2026-10-12 (#1583, T183): reverted from the 2026-10-10
    # 1.26 whole-dollar band (#1290) to the strict half-`cash` cent, scaled per
    # fill in `reconcile` and no longer tied to `max_orders_per_run`.
    assert r.reconcile_cash_tolerance == pytest.approx(0.01)
    # #1627: the relative tolerance a stock dividend's `CIL` cash-in-lieu is booked
    # against (fractional remainder x the reference price); the ex-date valuation
    # sits below the pre-ex close, so ~10% passes and more halts.
    assert r.cash_in_lieu_tolerance == pytest.approx(0.10)
    # #1762 (T249): the sessions after a merger's payable date its cash may post.
    assert r.reconcile_merger_lag_sessions == 5
    assert r.reconcile_dividend_credit_sessions == 25
    assert r.reconcile_dividend_exhaustive_dues == 8
    assert r.reconcile_dividend_subset_states == 10_000
    # #411: the premium a delisted holding's late cash may carry over its last close.
    assert r.delisting_cash_max_premium == pytest.approx(0.10)


def test_risk_break_keys_default_to_the_2266_amendment() -> None:
    """Paper spec amendment 2026-10-26 (#2266) item 5, open questions 39 to 41:
    the six frozen break keys and their decided defaults, all in the dump."""
    r = _settings().risk
    assert r.break_materiality_usd == pytest.approx(25.0)
    assert r.break_materiality_bps == pytest.approx(5.0)
    assert r.break_max_age_sessions == 5
    assert r.max_open_breaks == 3
    assert r.max_open_break_share == pytest.approx(0.02)
    assert r.break_cause_lookback_sessions == 10
    assert set(_BREAK_KEYS) <= set(r.model_dump())


_BREAK_KEYS = (
    "break_materiality_usd",
    "break_materiality_bps",
    "break_max_age_sessions",
    "max_open_breaks",
    "max_open_break_share",
    "break_cause_lookback_sessions",
)


@pytest.mark.parametrize("field", _BREAK_KEYS)
def test_risk_break_keys_accept_zero(field: str) -> None:
    """Item 5: validated >= 0, 0 allowed (a materiality and a cap of 0 turn every
    break back into a halt, ADR 0025 Reversibility)."""
    assert getattr(Settings(_env_file=None, risk={field: 0}).risk, field) == 0


@pytest.mark.parametrize("field", _BREAK_KEYS)
@pytest.mark.parametrize("value", [-1, float("nan"), float("inf")])
def test_risk_break_keys_refuse_negative_and_non_finite(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk={field: value})


@pytest.mark.parametrize(
    "override",
    [
        {"max_open_break_share": 1.01},
        {"break_materiality_bps": 10_001},
        {"max_open_breaks": 1.5},
        {"break_max_age_sessions": 2.5},
        {"break_cause_lookback_sessions": 0.5},
    ],
)
def test_risk_break_keys_refuse_out_of_range(override: dict[str, object]) -> None:
    """The share is a fraction of equity, bps at most 100 %, the counts whole."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk=override)


@pytest.mark.parametrize("value", [-1, 1.5])
def test_risk_reconcile_merger_lag_sessions_is_a_whole_count_of_at_least_zero(
    value: float,
) -> None:
    """Paper spec amendment #1762 item 10: 0 is allowed (any payment after the
    payable date halts, open question 23 (b)); a negative or fractional count is not."""
    assert (
        Settings(
            _env_file=None, risk={"reconcile_merger_lag_sessions": 0}
        ).risk.reconcile_merger_lag_sessions
        == 0
    )
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk={"reconcile_merger_lag_sessions": value})


@pytest.mark.parametrize("value", [0, 56, 1.5])
def test_risk_reconcile_dividend_credit_sessions_bounds(value: float) -> None:
    assert (
        Settings(
            _env_file=None, risk={"reconcile_dividend_credit_sessions": 1}
        ).risk.reconcile_dividend_credit_sessions
        == 1
    )
    assert (
        Settings(
            _env_file=None, risk={"reconcile_dividend_credit_sessions": 55}
        ).risk.reconcile_dividend_credit_sessions
        == 55
    )
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk={"reconcile_dividend_credit_sessions": value})


def test_risk_max_skip_share_defaults_to_a_tenth() -> None:
    """Paper spec amendment 2026-10-18 item 3 (T202, ADR 0010's amended table row):
    the skip cap's share of the plan, default 0.10, beside the floor
    `max_skips_per_run` = 10."""
    r = _settings().risk
    assert r.max_skip_share == pytest.approx(0.10)
    assert "max_skip_share" in r.model_dump()


@pytest.mark.parametrize("value", [0.0, 0.10, 0.25])
def test_risk_max_skip_share_accepts_zero_to_a_quarter(value: float) -> None:
    """Validated in [0, 0.25], both ends included: 0 is how a window frozen before
    the key reads it (`frozen_risk`)."""
    assert Settings(_env_file=None, risk={"max_skip_share": value}).risk.max_skip_share == value


@pytest.mark.parametrize("value", [-0.01, 0.2501, 0.26, 1.0, float("nan"), float("inf")])
def test_risk_max_skip_share_outside_zero_to_a_quarter_rejected(value: float) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk={"max_skip_share": value})


def test_alpaca_cash_in_lieu_max_lag_sessions_default() -> None:
    assert _settings().alpaca.cash_in_lieu_max_lag_sessions == 10
    with pytest.raises(ValidationError):
        Settings(_env_file=None, alpaca={"cash_in_lieu_max_lag_sessions": -1})


@pytest.mark.parametrize(
    "field",
    [
        "max_position_weight",
        "max_order_notional_fraction",
        "max_gross_exposure",
        "max_drawdown",
        "whole_share_price_buffer",
        "max_unspent_cash_fraction",
        "cash_in_lieu_tolerance",
        "delisting_cash_max_premium",
    ],
)
@pytest.mark.parametrize("value", [-0.01, 1.01, float("nan")])
def test_risk_fractions_outside_unit_interval_rejected(field: str, value: float) -> None:
    """Every `risk.*` fraction is a share in [0, 1]; above 1 would be leverage."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk={field: value})


@pytest.mark.parametrize("value", [0, -1])
def test_risk_max_fill_lag_sessions_at_least_one(value: int) -> None:
    """Validated >= 1 (spec): the bound is measured in whole sessions past the anchor."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk={"max_fill_lag_sessions": value})


@pytest.mark.parametrize(
    "override",
    [
        {"max_orders_per_run": 0},
        {"max_skips_per_run": -1},
        {"max_rejections_per_run": -1},
        {"clock_max_sessions_late": -1},
        {"min_order_notional": -1.0},
        {"max_broker_clock_skew_seconds": -1.0},
        {"reconcile_quantity_tolerance": -1e-6},
        {"reconcile_cash_tolerance": float("inf")},
        {"cash_in_lieu_tolerance": float("inf")},
        {"max_position_weigth": 0.05},
    ],
)
def test_risk_rejects_nonsense_and_unknown_keys(override: dict[str, object]) -> None:
    """The section is frozen into the window by name (req 14): a typo must fail, never
    fall back to a default."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk=override)


def test_paper_defaults() -> None:
    p = _settings().paper
    # ADR 0017 part C, open question 2: six months, a quarter of weeks, a quarter of
    # sessions; `paper start` freezes the window's cadence's entry as a scalar.
    assert p.min_rebalances == {"month_end": 6, "week_end": 13, "daily": 63}
    # One k at every cadence (ADR 0017 open question 6): a scalar, never a table.
    assert p.tracking_k == pytest.approx(2.0)
    assert p.tracking_rule == "residual"  # T70, ADR 0005 amendment 2026-10-09 (#247 Q4)
    assert p.max_catch_up_sessions == 5
    assert p.submit_window_before_open_minutes == 90
    assert p.submit_window_after_open_minutes == 30
    # T70, ADR 0006 amendment 2026-10-09: checked against Probe 3's measured paper fill
    # latency (worst whole-share fill 118.5 s after the open) and kept.
    assert p.sell_wait_seconds == pytest.approx(900.0)
    assert p.poll_interval_seconds == pytest.approx(15.0)
    assert p.accept_wait_seconds == pytest.approx(30.0)
    assert p.fill_read_overlap_seconds == pytest.approx(60.0)
    assert p.order_id_prefix == "tp"
    assert p.book_id == DEFAULT_BOOK_ID == "main"
    assert p.live_capital_reference == pytest.approx(100.0)
    assert p.min_override_reason_chars == 20
    # Spec amendment 2026-10-12 (#1550, T188), open question 15 (a): only an empty
    # universe is a collapse by the floor; a halving against the last plan by the drop.
    assert p.min_universe_names == 1
    assert p.max_universe_drop_fraction == pytest.approx(0.5)


def test_paper_exam_keys_default_to_the_pinned_values() -> None:
    """ADR 0016 amendment 2026-11-07 (#3143, T381): the group-sequential exam's five keys."""
    p = _settings().paper
    assert p.exam_looks_months == [12, 24, 36]
    assert p.exam_bounds == [4.762, 3.367, 2.750]
    assert p.exam_futility_months == 6
    assert p.exam_max_count == 4
    assert p.exam_min_insample_skew == -0.85
    # T381a freezes them into exam windows only; they are not req 14's keys.
    assert not {
        "exam_looks_months",
        "exam_bounds",
        "exam_futility_months",
        "exam_max_count",
        "exam_min_insample_skew",
    } & set(FROZEN_PAPER_KEYS)


@pytest.mark.parametrize(
    ("override", "names"),
    [
        ({"exam_looks_months": [12, 24]}, "exam_looks_months"),
        ({"exam_looks_months": [12, 24, 48]}, "exam_looks_months"),
        ({"exam_looks_months": [6, 12, 24, 36]}, "exam_looks_months"),
        ({"exam_looks_months": [24, 12, 36]}, "exam_looks_months"),
        ({"exam_bounds": [4.761, 3.367, 2.750]}, "exam_bounds at month 12"),
        ({"exam_bounds": [4.762, 3.366, 2.750]}, "exam_bounds at month 24"),
        ({"exam_bounds": [4.762, 3.367, 2.749]}, "exam_bounds at month 36"),
        ({"exam_bounds": [4.762, 3.367]}, "one bound per look"),
        ({"exam_bounds": [4.762, 3.367, 2.750, 2.0]}, "one bound per look"),
        ({"exam_futility_months": 5}, "exam_futility_months"),
        ({"exam_futility_months": 12}, "exam_futility_months"),
        ({"exam_max_count": 5}, "exam_max_count"),
        ({"exam_min_insample_skew": -0.851}, "exam_min_insample_skew"),
        ({"exam_min_insample_skew": -1.0}, "exam_min_insample_skew"),
    ],
)
def test_paper_exam_keys_refuse_a_looser_exam(override: dict[str, object], names: str) -> None:
    """The exam can be made stricter in config, never looser (ADR 0016, #3143)."""
    with pytest.raises(ValidationError, match=names):
        Settings(_env_file=None, paper=override)


def test_paper_exam_keys_accept_a_stricter_exam() -> None:
    """Higher bounds, a smaller budget and a higher skew guard are all stricter."""
    stricter = {
        "exam_bounds": [5.0, 3.367, 3.0],
        "exam_max_count": 2,
        "exam_min_insample_skew": -0.5,
    }
    p = Settings(_env_file=None, paper=stricter).paper
    assert p.exam_bounds == [5.0, 3.367, 3.0]
    assert p.exam_max_count == 2
    assert p.exam_min_insample_skew == -0.5
    with pytest.raises(ValidationError):
        Settings(_env_file=None, paper={"exam_max_count": -1})
    with pytest.raises(ValidationError):
        Settings(_env_file=None, paper={"exam_bounds": [float("inf"), 3.367, 2.750]})


def test_paper_tracking_rule_residual_accepted_and_others_rejected() -> None:
    assert Settings(_env_file=None, paper={"tracking_rule": "raw"}).paper.tracking_rule == "raw"
    assert Settings(_env_file=None, paper={"tracking_rule": "residual"}).paper.tracking_rule == (
        "residual"
    )
    with pytest.raises(ValidationError):
        Settings(_env_file=None, paper={"tracking_rule": "net"})


def test_paper_poll_interval_never_above_accept_wait() -> None:
    """Spec req 3(f): `Settings` rejects a poll interval above the accept wait."""
    with pytest.raises(ValidationError, match="poll_interval_seconds"):
        Settings(_env_file=None, paper={"poll_interval_seconds": 31.0, "accept_wait_seconds": 30.0})
    equal = {"poll_interval_seconds": 30.0, "accept_wait_seconds": 30.0}
    assert Settings(_env_file=None, paper=equal).paper.poll_interval_seconds == pytest.approx(30.0)


def test_paper_accept_wait_max_defaults_to_300_and_is_live() -> None:
    """Paper spec amendment 2026-10-18 items 4 and 11 (T202b): the longer
    acknowledgement poll's bound, default 300 s, read at run time (never frozen)."""
    p = _settings().paper
    assert p.accept_wait_max_seconds == pytest.approx(300.0)
    assert "accept_wait_max_seconds" not in FROZEN_PAPER_KEYS


def test_paper_accept_wait_max_never_below_accept_wait() -> None:
    """Item 4: `paper.accept_wait_max_seconds` is validated >= `accept_wait_seconds`;
    equal is the old single deadline, and below it names the key (an accept wait
    of 301 s is above the default bound of 300 s)."""
    with pytest.raises(ValidationError, match="accept_wait_max_seconds"):
        Settings(
            _env_file=None, paper={"accept_wait_seconds": 30.0, "accept_wait_max_seconds": 29.5}
        )
    with pytest.raises(ValidationError, match="accept_wait_max_seconds"):
        Settings(_env_file=None, paper={"accept_wait_seconds": 301.0})
    equal = {"accept_wait_seconds": 30.0, "accept_wait_max_seconds": 30.0}
    paper = Settings(_env_file=None, paper=equal).paper
    assert paper.accept_wait_max_seconds == pytest.approx(30.0)


@pytest.mark.parametrize(
    "override",
    [
        {"min_rebalances": 0},
        {"min_rebalances": 6},
        {"min_rebalances": {"month_end": 6, "week_end": 13}},
        {"min_rebalances": {"month_end": 6, "week_end": 13, "daily": 0}},
        {"min_rebalances": {"month_end": 6, "week_end": 13, "daily": 63, "quarter_end": 2}},
        {"tracking_k": -1.0},
        {"max_catch_up_sessions": -1},
        {"submit_window_before_open_minutes": -1},
        {"submit_window_after_open_minutes": -1},
        {"sell_wait_seconds": -1.0},
        {"poll_interval_seconds": 0.0},
        {"accept_wait_seconds": 0.0},
        {"fill_read_overlap_seconds": -1.0},
        {"order_id_prefix": ""},
        {"order_id_prefix": "t p"},
        {"book_id": ""},
        {"book_id": "a-b"},
        {"book_id": "a:b"},
        {"live_capital_reference": 0.0},
        {"min_override_reason_chars": 0},
        {"min_universe_names": 0},
        {"max_universe_drop_fraction": -0.1},
        {"max_universe_drop_fraction": 1.5},
        {"tracking_k": float("nan")},
        {"min_rebalance": 6},
    ],
)
def test_paper_rejects_nonsense_and_unknown_keys(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, paper=override)


def test_paper_universe_collapse_keys_accept_their_bounds() -> None:
    """`paper.max_universe_drop_fraction` is in [0, 1] (1.0 turns the drop rule off) and
    `paper.min_universe_names` is at least 1 (#1550, T188)."""
    for fraction in (0.0, 1.0):
        paper = Settings(_env_file=None, paper={"max_universe_drop_fraction": fraction}).paper
        assert paper.max_universe_drop_fraction == fraction
    assert Settings(_env_file=None, paper={"min_universe_names": 1}).paper.min_universe_names == 1
    # Refused by the bounds themselves, not as unknown keys.
    with pytest.raises(ValidationError, match="greater than or equal to 1"):
        Settings(_env_file=None, paper={"min_universe_names": 0})
    with pytest.raises(ValidationError, match="less than or equal to 1"):
        Settings(_env_file=None, paper={"max_universe_drop_fraction": 1.5})
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        Settings(_env_file=None, paper={"max_universe_drop_fraction": -0.1})


def test_paper_min_rebalances_table_overrides_one_cadence() -> None:
    """The table is the config key (ADR 0017 part C); an override restates every
    cadence, and the validator names a missing one."""
    table = {"month_end": 6, "week_end": 10, "daily": 63}
    assert Settings(_env_file=None, paper={"min_rebalances": table}).paper.min_rebalances == table
    with pytest.raises(ValidationError, match="missing an entry for"):
        Settings(_env_file=None, paper={"min_rebalances": {"month_end": 6, "week_end": 13}})


def test_frozen_paper_keys_are_the_req_14_names() -> None:
    assert FROZEN_PAPER_KEYS == (
        "tracking_k",
        "min_rebalances",
        "tracking_rule",
        "max_catch_up_sessions",
        "min_override_reason_chars",
        "max_stale_mark_sessions",  # #1763; a window frozen before it reads 0
    )
    assert set(FROZEN_PAPER_KEYS) <= set(PaperConfig.model_fields)
    # The universe-collapse keys are read at run time, never frozen (#1550, T188), so
    # the windows open before them are covered from the merge.
    assert {"min_universe_names", "max_universe_drop_fraction"} <= set(PaperConfig.model_fields)
    assert not {"min_universe_names", "max_universe_drop_fraction"} & set(FROZEN_PAPER_KEYS)


def test_frozen_execution_keys_cover_fill_price() -> None:
    """#366 Q20 (owner): `execution.fill_price` freezes into the paper window
    beside the `paper.*` keys, read from `frozen_json`, never live `Settings`."""
    assert FROZEN_EXECUTION_KEYS == ("fill_price",)
    assert set(FROZEN_EXECUTION_KEYS) <= set(ExecutionConfig.model_fields)


def test_dashboard_page_row_limit_defaults_to_500_and_must_be_positive() -> None:
    """ADR 0011, #273: bounds every per-row read a page makes over the journal."""
    assert _settings().dashboard.page_row_limit == 500
    for bad in (0, -1):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, dashboard={"page_row_limit": bad})


def test_status_slippage_sessions_defaults_and_must_be_positive() -> None:
    """#1741: `paper status` reads only the newest N order sessions for the slippage
    line; N is config, never hardcoded."""
    assert _settings().paper.status_slippage_sessions == 20
    for bad in (0, -1):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, paper={"status_slippage_sessions": bad})


def test_research_experiments_dir_defaults_to_docs_experiments() -> None:
    """docs/specs/research-registry.md req 2, req 14: the one key `experiment
    register`/`dataset register` read from; no env var (spec, Config keys)."""
    assert _settings().research.experiments_dir == "docs/experiments"
    overridden = Settings(
        _env_file=None, research={"experiments_dir": "tests/fixtures/experiments"}
    )
    assert overridden.research.experiments_dir == "tests/fixtures/experiments"


def test_research_labeling_defaults() -> None:
    """Research-labeling spec, amendment 2026-10-06's config table (plan T119): every
    key and default; the two ceilings and the key are zero/absent in code."""
    research = _settings().research
    assert research.spend_ceiling_usd_month == 0.0
    assert research.spend_ceiling_usd_total == 0.0
    labeling = research.labeling
    assert labeling.api_base_url == "https://api.typesafe.ai/v1"
    assert labeling.price_usd_per_million_input_tokens == 0.042
    assert labeling.chars_per_token == 2.5
    assert labeling.max_packet_tokens == 8000
    assert labeling.exhibit_max_chars == 4000
    assert labeling.item_max_chars == 4000
    assert labeling.eightk_max_chars == 12000
    assert labeling.context_before_days == 45
    assert labeling.context_after_days == 20
    assert labeling.marker_after_days == 400
    # Owner decision 2026-10-06 question 5 (E14), not the body's list.
    assert labeling.eightk_items == ["3.01", "2.01", "1.03", "5.01", "3.03", "1.01", "8.01"]
    assert labeling.requests_per_second == 2.0
    assert labeling.request_timeout_seconds == 60.0
    assert labeling.max_attempts == 3
    # The amendment removed these two keys.
    assert not hasattr(labeling, "estimate_margin")
    assert not hasattr(labeling, "batch_max_usd")
    assert _settings().typesafe_api_key is None


def test_research_data_dir_is_under_the_repo_and_independent_of_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    data_dir = Path(_settings().research.data_dir)
    assert data_dir.is_absolute()
    assert data_dir == Path(__file__).resolve().parents[1] / "data" / "research"


def test_research_ceilings_and_key_come_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The three variables the spec names (req 8, req 17) and nothing else."""
    monkeypatch.setenv("RESEARCH__SPEND_CEILING_USD_MONTH", "40")
    monkeypatch.setenv("RESEARCH__SPEND_CEILING_USD_TOTAL", "40")
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-key-abc123")
    monkeypatch.setenv("RESEARCH__DATA_DIR", "/tmp/research-x")
    s = _settings()
    assert s.research.spend_ceiling_usd_month == 40.0
    assert s.research.spend_ceiling_usd_total == 40.0
    assert s.research.data_dir == "/tmp/research-x"
    assert s.typesafe_api_key is not None
    assert s.typesafe_api_key.get_secret_value() == "ts-key-abc123"


@pytest.mark.parametrize(
    ("section", "values"),
    [
        ("research", {"spend_ceiling_usd_month": -1.0}),
        ("research", {"spend_ceiling_usd_total": -0.01}),
        ("research", {"spend_ceiling_usd_total": float("inf")}),
        ("labeling", {"api_base_url": "http://api.typesafe.ai/v1"}),
        ("labeling", {"chars_per_token": 0}),
        ("labeling", {"max_packet_tokens": 0}),
        ("labeling", {"exhibit_max_chars": 0}),
        ("labeling", {"item_max_chars": 0}),
        ("labeling", {"eightk_max_chars": 0}),
        ("labeling", {"context_before_days": -1}),
        ("labeling", {"requests_per_second": 0}),
        ("labeling", {"request_timeout_seconds": 0}),
        ("labeling", {"max_attempts": 0}),
        ("labeling", {"price_usd_per_million_input_tokens": 0}),
        ("labeling", {"eightk_items": []}),
        ("labeling", {"eightk_items": ["3.01", "3.01"]}),
        ("labeling", {"eightk_items": ["Item 3.01"]}),
        ("labeling", {"estimate_margin": 0.25}),
    ],
)
def test_research_labeling_rejects_nonsense(section: str, values: dict[str, object]) -> None:
    research: dict[str, object] = dict(values) if section == "research" else {"labeling": values}
    with pytest.raises(ValidationError):
        Settings(_env_file=None, research=research)


@pytest.mark.parametrize("value", ["inf", "nan", "-1"])
def test_research_ceilings_from_the_environment_reject_nonsense(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("RESEARCH__SPEND_CEILING_USD_TOTAL", value)
    with pytest.raises(ValidationError):
        _settings()


def test_typesafe_key_is_redacted_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec req 17: a `SecretStr` in `secret_values`, so `clean_message` (and
    `cli_record`, which uses the same set) redacts it; absent from repr/str."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-key-abc123")
    s = _settings()
    for blob in (repr(s), str(s), repr(s.typesafe_api_key)):
        assert "ts-key-abc123" not in blob
    cleaned = clean_message("401 for Bearer ts-key-abc123 on systemone", s)
    assert "ts-key-abc123" not in cleaned
    assert "[redacted]" in cleaned


def test_alerts_channels_default_store_and_macos() -> None:
    """#247 Q2: `[store, macos]`; `email` only when the owner sets the `ALERT_*` variables."""
    assert _settings().alerts.channels == ["store", "macos"]
    with_email = ["store", "macos", "email"]
    assert Settings(_env_file=None, alerts={"channels": with_email}).alerts.channels == with_email


def test_alerts_delivery_timeout_defaults_to_ten_seconds_and_must_be_positive() -> None:
    """T57: bounds one `osascript` call or SMTP socket operation; the spec names no value."""
    assert _settings().alerts.delivery_timeout_seconds == 10.0
    for bad in (0, -1.0):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, alerts={"delivery_timeout_seconds": bad})


@pytest.mark.parametrize(
    "channels",
    [["macos"], [], ["store", "store"], ["store", "push"]],
)
def test_alerts_channels_require_store_once_and_known_names(channels: list[str]) -> None:
    """`store` is always a channel (spec req 11); a paid push service needs a budget change."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, alerts={"channels": channels})


def test_alerts_channels_require_a_non_store_channel() -> None:
    """#366 Q22 (iii), #515/#416: `store`-only would make `deliver_without_store`
    (the halt path's `kill_switch_write_failed` alert, which never touches the
    store) deliver through nothing at all."""
    with pytest.raises(ValidationError, match="non-store"):
        Settings(_env_file=None, alerts={"channels": ["store"]})


_ALL_EMAIL_SETTINGS: dict[str, str] = {
    "alert_smtp_host": "smtp.example.com",
    "alert_smtp_user": "alerts-user",
    "alert_smtp_password": "hunter2",
    "alert_email_to": "owner@example.com",
}


def test_alerts_email_channel_with_nothing_set_refuses() -> None:
    """#544: `channels=[store, email]` with every `ALERT_*` variable unset passed
    #543's "at least one non-store channel is listed" check but left
    `kill_switch_write_failed` reaching nobody, since `email` can never actually
    deliver. The owner's #366 Q22 (iii) answer requires a *usable* channel.

    This refuses with a plain `ValueError`, not a `ValidationError`: a whole-model
    pydantic validator's `ValidationError` embeds the raw constructor input (every
    field, including any other secret passed alongside `alerts=...`) in its
    `input_value`, which `_validate_alert_channel_is_usable` is deliberately
    structured to avoid (see its docstring in `config.py`)."""
    with pytest.raises(ValueError, match="ALERT_SMTP_HOST"):
        Settings(_env_file=None, alerts={"channels": ["store", "email"]})


def test_alerts_email_channel_with_every_setting_loads() -> None:
    s = Settings(_env_file=None, alerts={"channels": ["store", "email"]}, **_ALL_EMAIL_SETTINGS)
    assert s.alerts.channels == ["store", "email"]


def test_alerts_email_channel_names_the_single_missing_variable() -> None:
    """Only the actually-missing variable is named; nothing else, and never a value."""
    partial = {k: v for k, v in _ALL_EMAIL_SETTINGS.items() if k != "alert_smtp_password"}
    with pytest.raises(ValueError) as exc_info:
        Settings(_env_file=None, alerts={"channels": ["store", "email"]}, **partial)
    message = str(exc_info.value)
    assert "ALERT_SMTP_PASSWORD" in message
    for other in ("ALERT_SMTP_HOST", "ALERT_SMTP_USER", "ALERT_EMAIL_TO"):
        assert other not in message
    for secret in _ALL_EMAIL_SETTINGS.values():
        assert secret not in message


def test_alerts_email_alongside_macos_needs_no_email_config() -> None:
    """`macos` alone is a usable non-store channel, so a config that also lists
    `email` (e.g. belt-and-suspenders) is not forced to configure it too."""
    s = Settings(_env_file=None, alerts={"channels": ["store", "macos", "email"]})
    assert s.alerts.channels == ["store", "macos", "email"]


def test_paper_and_alert_secrets_default_to_none() -> None:
    s = _settings()
    assert s.alpaca_paper_api_key is None
    assert s.alpaca_paper_api_secret is None
    assert s.alert_smtp_host is None
    assert s.alert_smtp_user is None
    assert s.alert_smtp_password is None
    assert s.alert_email_to is None
    assert s.alert_email_from is None


def test_paper_and_alert_secrets_absent_from_repr_and_str(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALPACA_PAPER_API_KEY", "pk-paper-abc123")
    monkeypatch.setenv("ALPACA_PAPER_API_SECRET", "ps-paper-secret456")
    monkeypatch.setenv("ALERT_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("ALERT_SMTP_USER", "alerts-user")
    monkeypatch.setenv("ALERT_SMTP_PASSWORD", "smtp-pass-789")
    monkeypatch.setenv("ALERT_EMAIL_TO", "jose@example.com")
    monkeypatch.setenv("ALERT_EMAIL_FROM", "alerts-sender@example.com")
    s = _settings()
    assert s.alpaca_paper_api_key is not None
    assert s.alpaca_paper_api_key.get_secret_value() == "pk-paper-abc123"
    assert s.alert_smtp_host == "smtp.example.com"
    for blob in (repr(s), str(s)):
        for secret in ("pk-paper-abc123", "ps-paper-secret456", "alerts-user", "smtp-pass-789"):
            assert secret not in blob
        assert "jose@example.com" not in blob
        assert "alerts-sender@example.com" not in blob


def test_paper_keys_are_separate_from_data_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """A live-capable data key never reaches the order path: the paper keys are their
    own variables and do not fall back to `ALPACA_API_KEY`/`ALPACA_API_SECRET`."""
    monkeypatch.setenv("ALPACA_API_KEY", "sk-live-abc123")
    monkeypatch.setenv("ALPACA_API_SECRET", "sk-live-secret456")
    s = _settings()
    assert s.alpaca_paper_api_key is None
    assert s.alpaca_paper_api_secret is None


def test_env_example_lists_phase_4_variables_but_never_alpaca_paper() -> None:
    """`alpaca.paper` is never listed as overridable (spec, Config keys); the paper keys,
    the invoker marker and the four `ALERT_*` variables are."""
    text = Path(__file__).resolve().parents[1] / ".env.example"
    upper = text.read_text(encoding="utf-8").upper()
    assert "ALPACA__PAPER" not in upper
    assert "ALPACA_PAPER=" not in upper
    for name in (
        "ALPACA_PAPER_API_KEY",
        "ALPACA_PAPER_API_SECRET",
        "TRADEPARTNER_INVOKED_BY",
        "ALERT_SMTP_HOST",
        "ALERT_SMTP_USER",
        "ALERT_SMTP_PASSWORD",
        "ALERT_EMAIL_TO",
    ):
        assert name in upper


# --- one paper key pair per book (ADR 0017 B.1, plan T153) -------------------


def test_main_keeps_todays_paper_variables_and_other_books_are_named_by_token() -> None:
    assert MAIN_BOOK_ID == DEFAULT_BOOK_ID == PaperConfig().book_id
    assert paper_key_variable_names("main") == ("ALPACA_PAPER_API_KEY", "ALPACA_PAPER_API_SECRET")
    assert paper_key_variable_names("daily1") == (
        "ALPACA_PAPER_BOOKS__DAILY1__API_KEY",
        "ALPACA_PAPER_BOOKS__DAILY1__API_SECRET",
    )


def test_a_books_pair_loads_from_the_environment_and_the_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The names `paper_key_variable_names` gives are the names `Settings` reads, from the
    shell and from `.env`; a half-set or mistyped pair still loads (the adapter refuses
    that book alone) and `main`'s variables are untouched."""
    monkeypatch.setenv("ALPACA_PAPER_API_KEY", "pk-main-111")
    monkeypatch.setenv("ALPACA_PAPER_API_SECRET", "ps-main-222")
    for name, value in zip(paper_key_variable_names("b"), ("pk-b-333", "ps-b-444"), strict=True):
        monkeypatch.setenv(name, value)
    env_file = tmp_path / "books.env"
    key_c, _secret_c = paper_key_variable_names("c")
    env_file.write_text(
        f"{key_c}=pk-c-555\nALPACA_PAPER_BOOKS__C__API_SECRT=typo-666\n", encoding="utf-8"
    )
    s = Settings(_env_file=env_file)
    assert s.alpaca_paper_api_key is not None and s.alpaca_paper_api_secret is not None
    assert s.alpaca_paper_api_key.get_secret_value() == "pk-main-111"
    assert s.alpaca_paper_api_secret.get_secret_value() == "ps-main-222"
    assert sorted(s.alpaca_paper_books) == ["b", "c"]
    b, c = s.alpaca_paper_books["b"], s.alpaca_paper_books["c"]
    assert b.api_key is not None and b.api_key.get_secret_value() == "pk-b-333"
    assert b.api_secret is not None and b.api_secret.get_secret_value() == "ps-b-444"
    assert c.api_key is not None and c.api_key.get_secret_value() == "pk-c-555"
    assert c.api_secret is None


def test_the_openfigi_key_loads_from_the_env_file_and_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3153: `OPENFIGI_API_KEY` set in `.env` (spec data-foundation, `.env.example`)
    reaches `Settings`, is in `secret_values` and never in repr/str."""
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    env_file = tmp_path / "figi.env"
    env_file.write_text("OPENFIGI_API_KEY=figi-synthetic-4242\n", encoding="utf-8")
    s = Settings(_env_file=env_file)
    assert s.openfigi_api_key is not None
    assert s.openfigi_api_key.get_secret_value() == "figi-synthetic-4242"
    assert "figi-synthetic-4242" in secret_values(s)
    assert "figi-synthetic-4242" not in repr(s) and "figi-synthetic-4242" not in str(s)
    assert Settings(_env_file=None).openfigi_api_key is None
    example = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    assert "# OPENFIGI_API_KEY=" in example


def test_book_pairs_default_empty_and_never_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALPACA_PAPER_API_KEY", "pk-main-111")
    monkeypatch.setenv("ALPACA_API_KEY", "sk-data-abc123")
    assert _settings().alpaca_paper_books == {}


def test_book_pairs_are_redacted_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every book's key and secret are in `secret_values` (so `clean_message` and the
    recorder's scrub redact them) and absent from repr/str."""
    for name, value in zip(
        paper_key_variable_names("b"), ("pk-book-b-777", "ps-book-b-888"), strict=True
    ):
        monkeypatch.setenv(name, value)
    s = _settings()
    assert {"pk-book-b-777", "ps-book-b-888"} <= set(secret_values(s))
    for blob in (repr(s), str(s), repr(s.alpaca_paper_books)):
        assert "pk-book-b-777" not in blob and "ps-book-b-888" not in blob
    cleaned = clean_message("401 for pk-book-b-777:ps-book-b-888", s)
    assert "pk-book-b-777" not in cleaned and "ps-book-b-888" not in cleaned


def test_env_example_names_the_per_book_pair_pattern() -> None:
    text = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    for name in paper_key_variable_names("daily"):
        assert f"# {name}=" in text
    assert "ALPACA_PAPER_BOOKS__<TOKEN>__API_KEY" in text
    assert "ALPACA_PAPER_BOOKS__<TOKEN>__API_SECRET" in text


@pytest.mark.parametrize("pair", [{"BFB": "BFB"}, {"bfb": "BF.B"}, {"BFB": "BF-B"}, {"B1": "B.B"}])
def test_alpaca_class_symbols_fails_closed_on_a_malformed_pair(pair: dict[str, str]) -> None:
    """#1219: a pair is an undotted ticker and a dotted class symbol, or the config refuses."""
    with pytest.raises(ValidationError, match="class_symbols"):
        Settings(_env_file=None, alpaca={"class_symbols": pair})


def test_research_claude_defaults_env_and_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    from tradepartner.config import Settings, clean_message, secret_values

    monkeypatch.delenv("RESEARCH_CLAUDE_API_KEY", raising=False)
    monkeypatch.delenv("RESEARCH__CLAUDE__SPEND_CEILING_USD_TOTAL", raising=False)
    settings = Settings(_env_file=None)
    claude = settings.research.claude
    assert (claude.api_base_url, claude.spend_ceiling_usd_total, claude.max_output_tokens) == (
        "https://api.anthropic.com",
        0.0,
        1024,
    )
    assert (
        claude.price_usd_per_million_input_tokens,
        claude.price_usd_per_million_output_tokens,
        claude.chars_per_token,
        claude.thinking,
        claude.effort,
    ) == (2.0, 10.0, 3.5, "between_tools", "low")
    assert (
        claude.requests_per_second,
        claude.request_timeout_seconds,
        claude.max_attempts,
        claude.anthropic_version,
    ) == (1.0, 120.0, 3, "2023-06-01")
    assert settings.research_claude_api_key is None
    monkeypatch.setenv("RESEARCH_CLAUDE_API_KEY", "synthetic-secret-123")
    monkeypatch.setenv("RESEARCH__CLAUDE__SPEND_CEILING_USD_TOTAL", "15")
    enabled = Settings(_env_file=None)
    assert enabled.research.claude.spend_ceiling_usd_total == 15
    assert "synthetic-secret-123" in secret_values(enabled)
    assert "synthetic-secret-123" not in repr(enabled)
    assert clean_message("value synthetic-secret-123", enabled) == "value [redacted]"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-other-key")
    monkeypatch.delenv("RESEARCH_CLAUDE_API_KEY")
    assert Settings(_env_file=None).research_claude_api_key is None


def test_research_claude_https_and_thinking_validation() -> None:
    from pydantic import ValidationError

    from tradepartner.config import ResearchClaudeConfig

    for value, field in (
        ({"api_base_url": "http://example.test"}, "api_base_url"),
        ({"thinking": "disabled"}, "thinking"),
    ):
        with pytest.raises(ValidationError) as raised:
            ResearchClaudeConfig(**value)
        assert raised.value.errors()[0]["loc"] == (field,)


# --- the model base URLs name their vendor's host only (#3654) ---------------


def _other_host_urls(host: str) -> list[str]:
    return [
        "https://example.test/v1",
        f"https://{host}.example.test/v1",
        f"https://user@{host}/v1",
        f"https://{host}:8443/v1",
    ]


@pytest.mark.parametrize("url", _other_host_urls("api.typesafe.ai"))
def test_labeling_api_base_url_refuses_any_host_but_the_vendors(url: str) -> None:
    """#3654: the labeling key is only ever sent to its vendor: another host, a
    look-alike suffix, userinfo and a non-443 port are refused at settings load."""
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None, research={"labeling": {"api_base_url": url}})
    text = str(raised.value)
    assert "research.labeling.api_base_url" in text
    assert url not in text and "example.test" not in text


@pytest.mark.parametrize("url", _other_host_urls("api.anthropic.com"))
def test_claude_api_base_url_refuses_any_host_but_the_vendors(url: str) -> None:
    with pytest.raises(ValidationError) as raised:
        Settings(_env_file=None, research={"claude": {"api_base_url": url}})
    text = str(raised.value)
    assert "research.claude.api_base_url" in text
    assert url not in text and "example.test" not in text


def test_the_default_model_base_urls_are_accepted() -> None:
    """The defaults load; the path stays free, the host is compared in lower case and
    an explicit port 443 is the same server."""
    Settings(_env_file=None)
    for url in (
        "https://api.typesafe.ai/v2",
        "https://API.TYPESAFE.AI/v1",
        "https://api.typesafe.ai:443/v1",
    ):
        loaded = Settings(_env_file=None, research={"labeling": {"api_base_url": url}})
        assert loaded.research.labeling.api_base_url == url
    claude = Settings(
        _env_file=None, research={"claude": {"api_base_url": "https://API.anthropic.com/"}}
    )
    assert claude.research.claude.api_base_url == "https://API.anthropic.com/"


# --- the health section's session-hole share (#1575, #1550 part c) ----------


def test_min_session_rows_share_defaults_to_an_empty_session_only() -> None:
    """The default `0.0` reports a session with no row at all and nothing
    else: the bar count moves with listings and delistings."""
    assert _settings().health.min_session_rows_share == 0.0


@pytest.mark.parametrize("share", [-0.1, 1.1, float("nan"), float("inf")])
def test_min_session_rows_share_stays_a_share(share: float) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, health={"min_session_rows_share": share})


def test_health_section_refuses_an_unknown_key() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, health={"min_session_rows": 0.5})


# --- coverage: the reference list (#1541, T180) --------------------------------

#: The spec amendment's default names, by ticker (BRK.B as the filer spells it).
_SPEC_REFERENCE_TICKERS = {
    "AAPL", "MSFT", "AMZN", "GOOGL", "META", "BRK.B", "JNJ", "JPM", "XOM", "UNH", "V",
    "HD", "CVX", "MRK", "KO", "PEP", "PFE", "CSCO", "WMT", "BAC", "DIS", "TMO",
    "IBM", "ABBV", "ABT", "MMM", "ALL", "FITB", "WHR", "PG",
}  # fmt: skip


def test_coverage_defaults_are_the_spec_amendments() -> None:
    cfg = Settings(_env_file=None).coverage
    assert cfg.sample_months == [6, 12]
    assert cfg.sample_from == date(2019, 12, 31)
    assert cfg.check_enabled is False
    refs = cfg.references()
    assert {r.ticker for r in refs} - {"FB"} == _SPEC_REFERENCE_TICKERS
    # Pinned CIKs, from company_tickers_exchange.json (2026-10-11).
    by_ticker = {(r.ticker, r.first): r.cik for r in refs}
    assert by_ticker[("IBM", None)] == "0000051143"
    assert by_ticker[("AAPL", None)] == "0000320193"
    assert by_ticker[("BRK.B", None)] == "0001067983"
    # Delisted names are left to the release's evidence (ANSYS, US Steel).
    assert not {"ANSS", "X"} & {r.ticker for r in refs}
    # P&G only up to the partial variant's note (spec open question 4).
    [pg] = [r for r in refs if r.ticker == "PG"]
    assert (pg.cik, pg.first, pg.last) == ("0000080424", None, date(2022, 9, 30))
    # A rename and a holding-company change split one name into two windows.
    meta = sorted((r.ticker, r.first, r.last) for r in refs if r.cik == "0001326801")
    assert meta == [("FB", None, date(2022, 6, 8)), ("META", date(2022, 6, 9), None)]
    xom = sorted((r.cik, r.first, r.last) for r in refs if r.ticker == "XOM")
    assert xom == [
        ("0000034088", None, date(2026, 6, 30)),
        ("0002115436", date(2026, 7, 1), None),
    ]
    assert len({(r.cik, r.ticker, r.first) for r in refs}) == len(refs)


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("0000051143:IBM", ReferenceName("0000051143", "IBM", None, None)),
        (
            "0000080424:PG::2022-09-30",
            ReferenceName("0000080424", "PG", None, date(2022, 9, 30)),
        ),
        (
            "0001326801:META:2022-06-09",
            ReferenceName("0001326801", "META", date(2022, 6, 9), None),
        ),
        (
            "CIK0001000016:FRST:2019-12-31:2019-12-31",
            ReferenceName("CIK0001000016", "FRST", date(2019, 12, 31), date(2019, 12, 31)),
        ),
    ],
)
def test_parse_reference_name(entry: str, expected: ReferenceName) -> None:
    assert parse_reference_name(entry) == expected


@pytest.mark.parametrize(
    "entry",
    [
        "IBM",
        "51143:IBM",
        "0000051143:",
        "0000051143:ibm",
        "0000051143:IBM:2020-13-01",
        "0000051143:IBM:2021-01-01:2020-01-01",
        "0000051143:IBM:2020-01-01:",
        "0000051143:IBM:2020-01-01:2021-01-01:extra",
        "0000051143 :IBM",
    ],
)
def test_reference_names_validator_refuses_a_bad_shape(entry: str) -> None:
    with pytest.raises(ValueError):
        parse_reference_name(entry)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, coverage={"reference_names": [entry]})


def test_reference_name_covers_its_window_inclusive() -> None:
    ref = parse_reference_name("0000051143:IBM:2020-01-02:2020-06-30")
    assert not ref.covers(date(2020, 1, 1))
    assert ref.covers(date(2020, 1, 2))
    assert ref.covers(date(2020, 6, 30))
    assert not ref.covers(date(2020, 7, 1))
    assert parse_reference_name("0000051143:IBM").covers(date(1990, 1, 2))


@pytest.mark.parametrize("months", [[], [0], [13], [6, 6]])
def test_sample_months_must_be_distinct_calendar_months(months: list[int]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, coverage={"sample_months": months})


def test_reference_names_must_not_be_empty() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, coverage={"reference_names": []})


def test_coverage_section_refuses_an_unknown_key() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, coverage={"check_enable": True})


def test_actions_backfill_floor_default_and_validation() -> None:
    assert AlpacaConfig().actions_backfill_floor == date(2020, 6, 1)
    with pytest.raises(ValidationError):
        AlpacaConfig(actions_backfill_floor="not-a-date")


# --- #1506 (T171c): the borrow-status snapshot -----------------------------------


def test_borrow_defaults_keep_the_snapshot_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off until T171d flips it; the thresholds and the keep as the spec sets
    them, the keep under the project root's `data/alpaca_assets`."""
    borrow = _settings().borrow
    assert borrow.enabled is False
    assert borrow.max_stale_sessions == 2
    assert borrow.max_vanished_share == pytest.approx(0.05)
    raw = Path(borrow.raw_dir)
    assert raw.is_absolute()
    assert raw == Path(__file__).resolve().parents[1] / "data" / "alpaca_assets"
    monkeypatch.setenv("BORROW__ENABLED", "true")
    monkeypatch.setenv("BORROW__RAW_DIR", "")
    configured = _settings().borrow
    assert configured.enabled is True
    assert configured.raw_dir == ""


@pytest.mark.parametrize(
    "borrow",
    [
        {"max_stale_sessions": -1},
        {"max_vanished_share": -0.01},
        {"max_vanished_share": 1.5},
        {"max_vanished_share": float("nan")},
        {"unknown_key": 1},
    ],
)
def test_invalid_borrow_config_is_rejected(borrow: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, borrow=borrow)


# --- coverage: the index answer key (#1682, T189b) -----------------------------


def test_the_index_keys_default_to_on_and_report_only() -> None:
    cfg = Settings(_env_file=None).coverage
    assert cfg.index_members is True
    assert cfg.index_max_missing is None
    assert cfg.computed_by_default is False


def test_a_set_index_threshold_computes_the_block_by_default() -> None:
    assert Settings(_env_file=None, coverage={"index_max_missing": 0}).coverage.computed_by_default
    assert Settings(_env_file=None, coverage={"check_enabled": True}).coverage.computed_by_default


def test_the_index_threshold_refuses_a_negative_count_and_needs_the_check_on() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, coverage={"index_max_missing": -1})
    with pytest.raises(ValidationError, match=r"needs coverage\.index_members on"):
        Settings(_env_file=None, coverage={"index_members": False, "index_max_missing": 5})
    off = Settings(_env_file=None, coverage={"index_members": False}).coverage
    assert off.index_members is False


def test_openfigi_defaults_are_disabled_and_bounded() -> None:
    from tradepartner.config import OpenfigiConfig

    config = OpenfigiConfig()
    assert config.enabled is False and config.max_disagreements is None
    assert config.limits(keyed=True) == (25, 6, 100)
    assert config.limits(keyed=False) == (25, 60, 5)
    assert OpenfigiConfig(jobs_per_request=100).limits(keyed=False)[2] == 5


def test_paper_run_lock_retry_defaults_and_bounds() -> None:
    """#3640: the run lock is retried for 0.25 s every 0.05 s by default; a zero wait
    is allowed (refuse at once), a zero poll is not, and neither key is frozen."""
    paper = Settings(_env_file=None).paper
    assert paper.run_lock_retry_seconds == pytest.approx(0.25)
    assert paper.run_lock_poll_seconds == pytest.approx(0.05)
    zero = Settings(_env_file=None, paper={"run_lock_retry_seconds": 0})
    assert zero.paper.run_lock_retry_seconds == 0
    for bad in ({"run_lock_retry_seconds": -0.1}, {"run_lock_poll_seconds": 0}):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, paper=bad)
    assert "run_lock_retry_seconds" not in FROZEN_PAPER_KEYS
    assert "run_lock_poll_seconds" not in FROZEN_PAPER_KEYS


def test_the_free_disk_floor_is_a_run_time_key_that_cannot_be_negative() -> None:
    """#1758: `paper.min_free_disk_gb` defaults above zero, 0 turns it off, a
    negative value is refused, and it is not frozen at `paper start`."""
    assert Settings(_env_file=None).paper.min_free_disk_gb > 0
    assert Settings(_env_file=None, paper={"min_free_disk_gb": 0}).paper.min_free_disk_gb == 0
    with pytest.raises(ValidationError):
        Settings(_env_file=None, paper={"min_free_disk_gb": -1})
    assert "min_free_disk_gb" not in FROZEN_PAPER_KEYS


# --- T210: the cost terms (backtest spec, amendment 2026-10-18 #1731, "Config keys") ---


def test_t210_cost_term_defaults_are_the_identity() -> None:
    """`costs.spread_bps=0.0`, `costs.impact_coeff=0.0`, `costs.adv_sessions=20`."""
    c = _settings().costs
    assert c.spread_bps == 0.0
    assert c.impact_coeff == 0.0
    assert c.adv_sessions == 20
    assert isinstance(c.adv_sessions, int)


def test_t210_cost_terms_accept_positive_values() -> None:
    c = Settings(
        _env_file=None, costs={"spread_bps": 2.5, "impact_coeff": 0.1, "adv_sessions": 60}
    ).costs
    assert (c.spread_bps, c.impact_coeff, c.adv_sessions) == (2.5, 0.1, 60)


@pytest.mark.parametrize("field", ["spread_bps", "impact_coeff"])
@pytest.mark.parametrize("value", [-1.0, float("nan"), float("inf")])
def test_t210_cost_terms_negative_or_non_finite_rejected(field: str, value: float) -> None:
    """A negative cost would pay the strategy to trade (`CostsConfig`'s rule)."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, costs={field: value})


@pytest.mark.parametrize("value", [0, -5])
def test_t210_adv_window_must_hold_a_session(value: int) -> None:
    """A median over no sessions is undefined."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, costs={"adv_sessions": value})


# --- risk.small_account (spec amendment 2026-10-18 item 8; ADR 0023 D6; T206) ---


def test_risk_small_account_is_off_by_default() -> None:
    """The open windows are unchanged: the section defaults off."""
    assert _settings().risk.small_account.enabled is False
    assert RiskConfig().small_account.enabled is False


def test_risk_small_account_turns_on_through_the_risk_section() -> None:
    on = Settings(_env_file=None, risk={"small_account": {"enabled": True}}).risk
    assert on.small_account.enabled is True
    # ADR 0010's limits are unchanged by the section.
    assert (on.max_position_weight, on.max_order_notional_fraction) == (0.05, 0.05)
    assert on.min_order_notional == pytest.approx(1.0)


@pytest.mark.parametrize(
    "section",
    [
        {"enabled": True, "min_names": 20},  # an unknown key in the section
        {"enable": True},  # a typo of the one key
        {"enabled": "sometimes"},  # not a boolean
    ],
)
def test_risk_small_account_refuses_unknown_keys_and_non_booleans(
    section: dict[str, object],
) -> None:
    """The section is frozen by name like the rest of `risk.*`: a typo or a
    nonsense value fails at load, never falls back to off."""
    assert Settings(_env_file=None, risk={"small_account": {"enabled": False}}).risk
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk={"small_account": section})


# The env-var form (#1807 re-review): `RISK__SMALL_ACCOUNT__ENABLED` is how the
# section is set beside the other `risk.*` keys. "true"/"false" load (any case); every
# other spelling of a boolean, and an int, is refused at load, never read as on.


@pytest.mark.parametrize(
    ("value", "enabled"),
    [("true", True), ("false", False), ("TRUE", True), ("False", False)],
)
def test_risk_small_account_loads_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str, enabled: bool
) -> None:
    monkeypatch.setenv("RISK__SMALL_ACCOUNT__ENABLED", value)
    assert Settings(_env_file=None).risk.small_account.enabled is enabled


@pytest.mark.parametrize("value", ["yes", "1", "on", "0"])
def test_risk_small_account_refuses_other_boolean_spellings_in_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("RISK__SMALL_ACCOUNT__ENABLED", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize("value", [1, 0, "yes", "1"])
def test_risk_small_account_refuses_an_int_or_other_spelling_in_the_section(
    value: object,
) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk={"small_account": {"enabled": value}})


# --- the short-side risk keys (ADR 0010 amendment 2026-10-19; paper spec #1872 items 7, 12;
# T231) ---------------------------------------------------------------------------------------

_SHORT_KEYS = {"max_short_weight": 0.05, "net_exposure_band": 0.10, "min_short_equity": 2000.0}


def _short_values(risk: RiskConfig) -> dict[str, float]:
    return {key: getattr(risk, key) for key in _SHORT_KEYS}


def test_short_risk_keys_default_to_the_adrs_placeholders() -> None:
    assert _short_values(RiskConfig()) == _SHORT_KEYS
    assert _short_values(_settings().risk) == _SHORT_KEYS


def test_short_risk_keys_are_set_through_the_risk_section() -> None:
    values = {"max_short_weight": 0.03, "net_exposure_band": 0.2, "min_short_equity": 5000.0}
    assert _short_values(Settings(_env_file=None, risk=values).risk) == values
    assert _short_values(RiskConfig(**values)) == values


def test_short_risk_keys_load_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK__MAX_SHORT_WEIGHT", "0.04")
    monkeypatch.setenv("RISK__NET_EXPOSURE_BAND", "0.15")
    monkeypatch.setenv("RISK__MIN_SHORT_EQUITY", "2500")
    assert _short_values(Settings(_env_file=None).risk) == {
        "max_short_weight": 0.04,
        "net_exposure_band": 0.15,
        "min_short_equity": 2500.0,
    }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_short_weight", -0.01),
        ("max_short_weight", 1.01),  # a fraction of equity, in [0, 1]
        ("max_short_weight", float("nan")),
        ("net_exposure_band", -0.01),
        ("net_exposure_band", 1.01),
        ("net_exposure_band", float("inf")),
        ("min_short_equity", -1.0),
        ("min_short_equity", float("nan")),
        ("min_short_equity", float("inf")),
    ],
)
def test_short_risk_keys_refuse_out_of_range_and_non_finite_values(key: str, value: float) -> None:
    """The key loads in range (so the refusal is the bound, not an unknown key)."""
    assert (
        getattr(Settings(_env_file=None, risk={key: _SHORT_KEYS[key]}).risk, key)
        == (_SHORT_KEYS[key])
    )
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk={key: value})


def test_the_dump_carries_the_short_keys_so_paper_start_freezes_them() -> None:
    dumped = RiskConfig().model_dump()
    assert {key: dumped[key] for key in _SHORT_KEYS} == _SHORT_KEYS
    assert RiskConfig.model_validate(dumped) == RiskConfig()


def _window(frozen: dict[str, object]) -> PaperWindowRow:
    stamp = datetime(2026, 10, 19, 13, 0, tzinfo=UTC)
    return PaperWindowRow(
        window_id=1,
        hypothesis_id=1,
        first_rebalance_session=date(2026, 10, 20),
        account_id="PA1",
        starting_cash=10_000.0,
        starting_equity=10_000.0,
        code_version="test",
        started_at=stamp,
        frozen_json=json.dumps(frozen, sort_keys=True),
        frozen_sha256="0" * 64,
        known_at=stamp,
        ingested_at=stamp,
    )


def _frozen_today(**overrides: object) -> dict[str, object]:
    """Today's default `risk.*` section as `paper start` freezes it."""
    frozen: dict[str, object] = {f"risk.{k}": v for k, v in RiskConfig().model_dump().items()}
    frozen.update({f"risk.{k}": v for k, v in overrides.items()})
    return frozen


def test_a_window_frozen_before_t231_reads_the_short_keys_at_their_defaults() -> None:
    """A `frozen_json` without the three keys (every window open today) is read,
    never refused, and is the default section (spec item 12): the running
    long-only books keep running."""
    frozen = {k: v for k, v in _frozen_today().items() if k[len("risk.") :] not in _SHORT_KEYS}
    read = frozen_risk(_window(frozen))
    assert _short_values(read) == _SHORT_KEYS
    assert read == RiskConfig()


def test_a_window_frozen_with_short_keys_reads_them_back() -> None:
    values = {"max_short_weight": 0.03, "net_exposure_band": 0.2, "min_short_equity": 5000.0}
    read = frozen_risk(_window(_frozen_today(**values)))
    assert _short_values(read) == values
    assert read != RiskConfig()


@pytest.mark.parametrize(
    ("key", "value"),
    [("max_short_weight", 1.5), ("net_exposure_band", -0.1), ("min_short_equity", -1.0)],
)
def test_a_window_frozen_with_a_bad_short_key_is_refused(key: str, value: float) -> None:
    """The same key in range reads back; out of range, `frozen_risk` refuses."""
    assert getattr(frozen_risk(_window(_frozen_today())), key) == _SHORT_KEYS[key]
    with pytest.raises(ValueError, match=key):
        frozen_risk(_window(_frozen_today(**{key: value})))


# --- the known-answer index check (#1598, T243) ---------------------------------


def test_index_check_defaults_are_the_amendments_eight_keys_plus_close_gap() -> None:
    """The T243 amendment's eight keys, plus `max_close_gap` (#3077) for `close-gap`."""
    cfg = Settings(_env_file=None).index_check
    assert cfg.model_dump() == {
        "start_month": "2019-08",
        "end_month": "2026-09",
        "check_only_symbols": ["RSP"],
        "equal_benchmark": "RSP",
        "cap_benchmark": "SPY",
        "worst_months": 10,
        "names_per_month": 5,
        "extreme_name_return": 0.60,
        "max_close_gap": 0.005,
    }


def test_index_check_refuses_a_symbol_in_both_lists() -> None:
    with pytest.raises(ValueError, match=r"index_check\.check_only_symbols \['RSP'\]"):
        Settings(_env_file=None, benchmarks=["SPY", "RSP"])
    with pytest.raises(ValueError, match="also in benchmarks"):
        Settings(_env_file=None, index_check={"check_only_symbols": ["SPY"]})
    assert Settings(_env_file=None, benchmarks=["SPY"]).benchmarks == ["SPY"]


@pytest.mark.parametrize(
    "bad",
    [
        {"start_month": "2019-13"},
        {"end_month": "2026-9"},
        {"start_month": "2026-09", "end_month": "2019-08"},
        {"worst_months": 0},
        {"names_per_month": 0},
        {"extreme_name_return": 0.0},
        {"extreme_name_return": float("nan")},
        {"unknown_key": 1},
    ],
)
def test_invalid_index_check_config_is_rejected(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, index_check=bad)


def test_index_check_is_in_no_hypothesis_key_set() -> None:
    from tradepartner.backtest.frozen import FROZEN_KEY_DEFAULTS

    assert not [k for k, _, _ in FROZEN_KEY_DEFAULTS if k.startswith("index_check")]


# --- the buy/hold buffer key (backtest spec amendment #657, T238) ----------------------


def test_hold_top_fraction_defaults_to_no_buffer() -> None:
    for s in (_settings().strategy, StrategyConfig()):
        assert s.hold_top_fraction == 0.0
        assert type(s.hold_top_fraction) is float


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"hold_top_fraction": 0.0}, 0.0),
        ({"hold_top_fraction": 0.20}, 0.20),
        ({"hold_top_fraction": 1.0}, 1.0),
        ({"top_fraction": 0.2, "hold_top_fraction": 0.2}, 0.0),  # normalised
        ({"top_fraction": 0.10, "hold_top_fraction": 0.10}, 0.0),
        ({"top_fraction": 1.0, "hold_top_fraction": 1.0}, 0.0),
        ({"top_fraction": 0.3, "hold_top_fraction": 0.3000001}, 0.3000001),
    ],
)
def test_hold_top_fraction_accepts_zero_or_top_to_one(
    override: dict[str, float], expected: float
) -> None:
    assert StrategyConfig(**override).hold_top_fraction == expected  # type: ignore[arg-type]
    validated = Settings.model_validate({"strategy": override}).strategy
    assert validated.hold_top_fraction == expected


def test_hold_top_fraction_below_top_is_refused_naming_both_keys() -> None:
    with pytest.raises(ValidationError, match=r"hold_top_fraction.*top_fraction"):
        StrategyConfig(top_fraction=0.10, hold_top_fraction=0.05)
    with pytest.raises(ValidationError, match=r"hold_top_fraction.*top_fraction"):
        StrategyConfig(hold_top_fraction=0.05)  # the default top_fraction is 0.10


@pytest.mark.parametrize("bad", [-0.1, 1.5, float("nan"), float("inf")])
def test_hold_top_fraction_rejects_out_of_range_values(bad: float) -> None:
    with pytest.raises(ValidationError):
        StrategyConfig(hold_top_fraction=bad)


def test_hold_top_fraction_with_hold_weighting_is_refused() -> None:
    with pytest.raises(ValidationError, match=r"hold_top_fraction.*hold"):
        StrategyConfig(weighting="hold", hold_top_fraction=0.20)
    # Normalised to the default, it is not a non-default value.
    assert StrategyConfig(weighting="hold", hold_top_fraction=0.10).hold_top_fraction == 0.0
    assert StrategyConfig(weighting="hold").hold_top_fraction == 0.0


def test_momentum_family_gains_the_buffer_key_and_count() -> None:
    spec = FAMILIES["momentum"]
    assert spec.sweepable_keys[-1] == "strategy.hold_top_fraction"
    assert spec.count_names[-1] == "n_retained"
    for other in ("oracle", "profitability", "combined"):
        assert "strategy.hold_top_fraction" not in FAMILIES[other].sweepable_keys  # type: ignore[index]
        assert "n_retained" not in FAMILIES[other].count_names  # type: ignore[index]


# --- the `portfolio` section (T219; backtest spec amendment #1872, item 1) -------------


def test_portfolio_defaults() -> None:
    """The five keys load at the values the spec's Config keys list gives."""
    for p in (_settings().portfolio, PortfolioConfig()):
        assert p.side == "long_only"
        assert p.gross_exposure == pytest.approx(1.0)
        assert p.net_exposure == pytest.approx(1.0)
        assert p.short_min_price == pytest.approx(5.0)
        assert p.short_cover_weight == pytest.approx(0.10)
        assert p.max_weight == 0.0
        assert p.sizing == "equal"
        assert p.vol_lookback_sessions == 63
    assert set(get_args(PortfolioConfig.model_fields["side"].annotation)) == {
        "long_only",
        "long_short",
    }


def test_portfolio_is_a_settings_section() -> None:
    assert Settings.model_fields["portfolio"].annotation is PortfolioConfig


@pytest.mark.parametrize(
    "override",
    [
        {"side": "long_short"},
        {"gross_exposure": 0.5, "net_exposure": 0.5},
        {"net_exposure": 0.5},
        {"short_min_price": 3.0},
        {"short_cover_weight": 0.2},
        {"max_weight": 0.1, "sizing": "inverse_vol", "vol_lookback_sessions": 20},
    ],
)
def test_portfolio_accepts_each_valid_non_default_after_t223(override: dict[str, object]) -> None:
    """The five keys now reach the engine through both validation paths."""
    if override == {"net_exposure": 0.5}:
        override = {"side": "long_short", **override}
    direct = PortfolioConfig(**override)  # type: ignore[arg-type]
    from_settings = Settings.model_validate({"portfolio": override}).portfolio
    assert direct == from_settings


@pytest.mark.parametrize(
    "override",
    [
        {"side": "bogus"},
        {"gross_exposure": 0.0},
        {"gross_exposure": 1.5},
        {"net_exposure": 2.0},
        {"short_min_price": 0.0},
        {"short_min_price": -1.0},
        {"short_cover_weight": 0.0},
        {"short_cover_weight": 1.5},
        {"max_weight": -0.1},
        {"max_weight": 1.5},
        {"sizing": "risk_parity"},
        {"vol_lookback_sessions": 1},
    ],
)
def test_portfolio_rejects_out_of_range_values(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        PortfolioConfig(**override)  # type: ignore[arg-type]


def test_portfolio_exposure_relation_is_pinned_for_t223() -> None:
    """The live validator enforces the gross/net relation."""
    row = {"short_min_price": 5.0, "short_cover_weight": 0.10}
    with pytest.raises(ValidationError, match="net_exposure"):
        PortfolioConfig(side="long_short", gross_exposure=0.5, net_exposure=0.8, **row)
    with pytest.raises(ValidationError, match="long_only"):
        PortfolioConfig(side="long_only", gross_exposure=1.0, net_exposure=0.5, **row)


# --- the borrow keys (T221; backtest spec amendment #1872, item 6) ----------------------


def test_borrow_key_defaults() -> None:
    """A long-only book pays no borrow and lists no sensitivity rate."""
    for costs in (_settings().costs, CostsConfig()):
        assert costs.borrow_bps_per_year == pytest.approx(0.0)
        assert costs.borrow_sensitivity_bps == []


def test_borrow_keys_accept_non_negative_rates() -> None:
    costs = CostsConfig(borrow_bps_per_year=30.0, borrow_sensitivity_bps=[0.0, 30.0, 300.0])
    assert costs.borrow_bps_per_year == pytest.approx(30.0)
    assert costs.borrow_sensitivity_bps == [0.0, 30.0, 300.0]


@pytest.mark.parametrize(
    "override",
    [{"borrow_bps_per_year": -1.0}, {"borrow_sensitivity_bps": [30.0, -0.5]}],
)
def test_a_negative_borrow_rate_is_refused(override: dict[str, object]) -> None:
    """A negative fee would pay the short book to hold its positions."""
    with pytest.raises(ValueError, match="borrow"):
        CostsConfig(**override)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("reconcile_dividend_exhaustive_dues", 0),
        ("reconcile_dividend_exhaustive_dues", 13),
        ("reconcile_dividend_subset_states", 0),
    ],
)
def test_risk_reconcile_dividend_search_bounds(key: str, value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk={key: value})


def test_ui_keys_default_and_validate() -> None:
    """T273 (#2170): display-only keys for the Home page."""
    ui = _settings().ui
    assert (ui.next_run_time_et, ui.holdings_rows) == ("08:05", 5)
    for bad in ("8:05", "24:00", "08:60", "0805", "", "08:05 ET"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ui={"next_run_time_et": bad})
    for rows in (0, -1):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ui={"holdings_rows": rows})
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ui={"unknown": 1})
    assert Settings(_env_file=None, ui={"next_run_time_et": "23:59"}).ui.next_run_time_et == "23:59"


def test_ui_kill_keys_default_and_validate() -> None:
    """T277 (#2268): the Stop button's reason cap and its wait on `paper kill`."""
    s = _settings()
    assert (s.ui.max_reason_chars, s.ui.kill_wait_seconds, s.ui.kill_wait_margin_seconds) == (
        500,
        None,
        30,
    )
    assert kill_wait_seconds(s) == s.store.writer_lock_retry_seconds + 30 == 330
    for key in ("max_reason_chars", "kill_wait_margin_seconds", "kill_wait_seconds"):
        for bad in (0, -1):
            with pytest.raises(ValidationError):
                Settings(_env_file=None, ui={key: bad})


def test_ui_lab_file_keys_default_and_validate() -> None:
    """T289 (#2319): the Lab listing's message cap and git timeout."""
    s = _settings()
    assert (s.ui.lab_message_chars, s.ui.lab_git_timeout_seconds) == (500, 10)
    for key in ("lab_message_chars", "lab_git_timeout_seconds"):
        for bad in (0, -1):
            with pytest.raises(ValidationError):
                Settings(_env_file=None, ui={key: bad})


def test_ui_kill_wait_seconds_must_exceed_the_kill_store_wait_by_the_margin() -> None:
    """ADR 0018's 2026-10-26 amendment: a caller's bound on `paper kill` must exceed
    its worst-case store wait (`store.writer_lock_retry_seconds`) by a margin, or a
    kill still waiting is reported as not confirmed; a set value not above the two
    together is refused at load."""
    valid = Settings(
        _env_file=None, store={"writer_lock_retry_seconds": 100}, ui={"kill_wait_seconds": 131}
    )
    assert kill_wait_seconds(valid) == 131
    for refused in (130, 100, 1):
        with pytest.raises(ValueError, match=r"ui\.kill_wait_seconds"):
            Settings(
                _env_file=None,
                store={"writer_lock_retry_seconds": 100},
                ui={"kill_wait_seconds": refused},
            )
    margin = Settings(
        _env_file=None,
        store={"writer_lock_retry_seconds": 100},
        ui={"kill_wait_margin_seconds": 50},
    )
    assert kill_wait_seconds(margin) == 150


def test_ui_lab_orphan_after_hours_defaults_to_24_and_must_be_positive() -> None:
    """T291 (#2304): how long an open lab registry row stays live before it is an orphan."""
    assert _settings().ui.lab_orphan_after_hours == 24
    assert Settings(_env_file=None, ui={"lab_orphan_after_hours": 6}).ui.lab_orphan_after_hours == 6
    for bad in (0, -1):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ui={"lab_orphan_after_hours": bad})


def test_ui_lab_poll_seconds_is_positive() -> None:
    assert Settings(_env_file=None).ui.lab_poll_seconds > 0
    assert Settings(_env_file=None, ui={"lab_poll_seconds": 4}).ui.lab_poll_seconds == 4
    with pytest.raises(ValueError):
        Settings(_env_file=None, ui={"lab_poll_seconds": 0})


def test_ui_lab_slot_grace_seconds_default_and_bounds() -> None:
    """#2357: the grace window while a slot file with no PID yet is protected."""
    assert _settings().ui.lab_slot_grace_seconds == 30.0
    assert (
        Settings(_env_file=None, ui={"lab_slot_grace_seconds": 15.0}).ui.lab_slot_grace_seconds
        == 15.0
    )
    for bad in (0, -1, -0.5):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ui={"lab_slot_grace_seconds": bad})


def test_ui_lab_tail_bytes_default_and_bounds() -> None:
    """#2357: the log tail size the Lab page shows."""
    assert _settings().ui.lab_tail_bytes == 4000
    assert Settings(_env_file=None, ui={"lab_tail_bytes": 2000}).ui.lab_tail_bytes == 2000
    for bad in (0, -1):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ui={"lab_tail_bytes": bad})


def test_ui_lab_ps_timeout_seconds_default_and_bounds() -> None:
    """#2357: the `ps` timeout when checking a child's start time."""
    assert _settings().ui.lab_ps_timeout_seconds == 10.0
    assert (
        Settings(_env_file=None, ui={"lab_ps_timeout_seconds": 5.0}).ui.lab_ps_timeout_seconds
        == 5.0
    )
    for bad in (0, -1, -0.5):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ui={"lab_ps_timeout_seconds": bad})


def test_events_sec_forms_defaults() -> None:
    """T305 (#2435): the six event forms, collection and reads both off."""
    s = Settings(_env_file=None)
    assert s.events.sec_forms == [
        "SC 13D",
        "SC 13D/A",
        "SCHEDULE 13D",
        "SCHEDULE 13D/A",
        "4",
        "4/A",
    ]
    assert s.events.sec_forms_enabled is False
    assert s.events.sec_forms_read_enabled is False


def test_events_sec_forms_refuses_empty_or_blank_and_unknown_keys() -> None:
    with pytest.raises(ValueError):
        Settings(_env_file=None, events={"sec_forms": []})
    with pytest.raises(ValueError):
        Settings(_env_file=None, events={"sec_forms": [" "]})
    with pytest.raises(ValueError):
        Settings(_env_file=None, events={"nope": 1})


def test_events_sec_forms_keys_sit_outside_every_frozen_canonical_set() -> None:
    """T305 (#2435): none of the three keys is a frozen key of any family, so changing
    one never changes a registered backtest input, its canonical set or its fingerprint;
    and `master.issuer_forms` is untouched."""
    from datetime import date

    from tradepartner.backtest import frozen, hypothesis

    keys = {"events.sec_forms", "events.sec_forms_enabled", "events.sec_forms_read_enabled"}
    assert keys.isdisjoint(hypothesis.frozen_keys())
    assert keys.isdisjoint(frozen.CANONICAL_EXCLUDED_KEYS)
    assert keys.isdisjoint({key for key, _default, _version in frozen.FROZEN_KEY_DEFAULTS})
    assert "events" not in {k.partition(".")[0] for k in hypothesis.frozen_keys()}
    fixture = Path(__file__).parent / "fixtures" / "hypotheses" / "fixture-momentum.md"
    parsed = hypothesis.parse_file(fixture)
    base = Settings(_env_file=None)
    flipped = Settings(
        _env_file=None,
        events={"sec_forms": ["4"], "sec_forms_enabled": True, "sec_forms_read_enabled": True},
    )
    # What a registration stores (and so its params hash and fingerprint) ignores them.
    stored = hypothesis.frozen_params(parsed, base)
    assert hypothesis.frozen_params(parsed, flipped) == stored
    assert not any(k.startswith("events.") for k in stored)
    assert frozen.fingerprint("momentum", stored, date(2019, 11, 29)) == frozen.fingerprint(
        "momentum", hypothesis.frozen_params(parsed, flipped), date(2019, 11, 29)
    )
    assert Settings(_env_file=None).master.issuer_forms[-2:] == ["25", "25-NSE"]


_BULK_KEYS = {
    "events.sec_forms_backfill_start",
    "events.form4_xml_price_below",
    "events.form4_zero_price_xml_codes",
    "events.form4_bulk_order_sample",
    "events.form4_multi_owner_xml",
    "events.sec_forms_max_requests",
    "events.form4_bulk_max_member_bytes",
}


def test_events_form4_bulk_keys_default_as_the_amendment_says() -> None:
    """T305b (#2498): backfill from 2016-01-01, under $1 goes to XML, a 0.00 price only
    for P and S, 20 order-sample accessions, 40,000 requests per run."""
    from datetime import date
    from decimal import Decimal

    e = Settings(_env_file=None).events
    assert e.sec_forms_backfill_start == date(2016, 1, 1)
    assert e.form4_xml_price_below == Decimal("1.00")
    assert e.form4_zero_price_xml_codes == ["P", "S"]
    assert e.form4_bulk_order_sample == 20
    assert e.form4_multi_owner_xml is True
    assert e.sec_forms_max_requests == 40_000


def test_events_form4_bulk_keys_refuse_nonsense() -> None:
    for bad in (
        {"form4_xml_price_below": 0},
        {"form4_xml_price_below": -1},
        {"form4_bulk_order_sample": 0},
        {"sec_forms_max_requests": 0},
        {"form4_bulk_order_sample": 1_001},
        {"sec_forms_max_requests": 200_001},
        {"form4_bulk_max_member_bytes": 0},
        {"form4_bulk_max_member_bytes": 8 * 1024**3 + 1},
        {"form4_zero_price_xml_codes": [" "]},
        {"sec_forms_backfill_start": "not-a-date"},
    ):
        with pytest.raises(ValueError):
            Settings(_env_file=None, events=bad)
    # An empty code list is allowed: no code sends a 0.00 price to XML.
    assert Settings(_env_file=None, events={"form4_zero_price_xml_codes": []}).events


def test_events_form4_bulk_keys_sit_outside_every_frozen_canonical_set() -> None:
    from tradepartner.backtest import frozen, hypothesis

    assert _BULK_KEYS.isdisjoint(hypothesis.frozen_keys())
    assert _BULK_KEYS.isdisjoint(frozen.CANONICAL_EXCLUDED_KEYS)
    assert _BULK_KEYS.isdisjoint({key for key, _default, _version in frozen.FROZEN_KEY_DEFAULTS})


# --- T345 (#2744): the local raw archive's path and disk floor (ADR 0028) ---


def test_raw_archive_defaults_name_no_path_and_a_ten_gb_floor() -> None:
    """No archive path is committed: unset by default, so the archive is off; the
    write floor defaults to ADR 0028's 10 GB."""
    s = _settings()
    assert s.tradepartner_raw_archive is None
    assert s.raw_archive.min_free_disk_gb == 10.0


def test_raw_archive_path_is_read_from_its_env_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADEPARTNER_RAW_ARCHIVE", str(tmp_path))
    monkeypatch.setenv("RAW_ARCHIVE__MIN_FREE_DISK_GB", "12.5")
    s = _settings()
    assert s.tradepartner_raw_archive is not None
    assert s.tradepartner_raw_archive.get_secret_value() == str(tmp_path)
    assert s.raw_archive.min_free_disk_gb == 12.5
    assert str(tmp_path) in secret_values(s)
    assert str(tmp_path) not in repr(s)


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_raw_archive_floor_cannot_be_turned_off(bad: float) -> None:
    """Fail closed: unlike `ingest.min_free_disk_gb`, 0 is not 'off' here."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, raw_archive={"min_free_disk_gb": bad})


def test_env_example_names_the_raw_archive_with_an_empty_value() -> None:
    """`.env.example` names the variable but commits no path or account (spec
    amendment #2714 item 2)."""
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    lines = [
        line.lstrip("# ").strip()
        for line in env_example.read_text(encoding="utf-8").splitlines()
        if "TRADEPARTNER_RAW_ARCHIVE" in line and "=" in line
    ]
    assert lines == ["TRADEPARTNER_RAW_ARCHIVE="]
    text = env_example.read_text(encoding="utf-8")
    assert "Mobile Documents" not in text and "CloudDocs" not in text


# --- T346 (#2751): the raw archive's bounded iCloud waits (ADR 0028 Upload, Disk) ---


def test_raw_archive_wait_defaults_follow_the_t354_probe() -> None:
    """T354 measured 20 MB uploaded in 11 s (docs/research/2026-10-31-icloud-status-
    probe.md) and the 2026-11-01 05:50 UTC follow-up run 200 MB in 41 s
    (`~/tradepartner-probes/icloud/evict-space-out.txt`): the bounded wait is
    max(300 s, 0.2 s per MB), polled every 5 s."""
    a = _settings().raw_archive
    assert a.upload_wait_min_s == 300.0
    assert a.download_wait_min_s == 300.0
    assert a.transfer_wait_s_per_mb == 0.2
    assert a.poll_interval_s == 5.0
    assert a.command_timeout_s == 60.0


@pytest.mark.parametrize(
    "key",
    [
        "upload_wait_min_s",
        "download_wait_min_s",
        "poll_interval_s",
        "command_timeout_s",
    ],
)
@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_raw_archive_waits_must_be_positive_and_finite(key: str, bad: float) -> None:
    """A zero wait would never confirm an upload (nothing evicted, safe but silent);
    an infinite one is not bounded. Both are refused."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, raw_archive={key: bad})


@pytest.mark.parametrize("bad", [-0.1, float("nan"), float("inf")])
def test_raw_archive_per_mb_wait_is_finite_and_not_negative(bad: float) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, raw_archive={"transfer_wait_s_per_mb": bad})


# --- T328a: the delisting failure-return policy (data-foundation amendment #2670) ------


def test_delisting_failure_return_defaults_to_the_last_close_exit() -> None:
    assert _settings().backtest.delisting_failure_return == "none"


@pytest.mark.parametrize("value", ["none", "failure_v1", "severe_v1"])
def test_delisting_failure_return_accepts_each_version(value: str) -> None:
    settings = Settings(_env_file=None, backtest={"delisting_failure_return": value})
    assert settings.backtest.delisting_failure_return == value


@pytest.mark.parametrize("value", ["default", "0%", "failure_v2", ""])
def test_delisting_failure_return_refuses_an_unknown_version(value: str) -> None:
    with pytest.raises(ValidationError, match="delisting_failure_return"):
        Settings(_env_file=None, backtest={"delisting_failure_return": value})


def test_delisting_policies_are_pinned_by_value() -> None:
    """Append-only: a version's numbers never change; a new map takes a new name.
    `NYSE_ARCA` and Cboe are unmapped, so the engine refuses them (never 0%)."""
    from tradepartner.config_backtest import DELISTING_POLICIES, DelistingFailureReturn

    assert set(DELISTING_POLICIES) == set(get_args(DelistingFailureReturn))
    pinned = {
        name: (dict(policy.shocks), policy.shock_unknown, policy.merger_window_sessions)
        for name, policy in DELISTING_POLICIES.items()
    }
    assert pinned == {
        "none": ({}, False, 0),
        "failure_v1": ({"NYSE": -0.30, "NYSE_AMERICAN": -0.30, "NASDAQ": -0.55}, False, 10),
        "severe_v1": ({"NYSE": -0.55, "NYSE_AMERICAN": -0.55, "NASDAQ": -1.00}, True, 10),
    }
    for policy in DELISTING_POLICIES.values():
        assert "NYSE_ARCA" not in policy.shocks
        assert all(-1.0 <= shock < 0.0 for shock in policy.shocks.values())
        with pytest.raises(TypeError):
            policy.shocks["NYSE_ARCA"] = 0.0  # type: ignore[index]


# --- T349 (#2714): rule 5 per-field source comparison keys ---

_COMPARE_KEYS = {
    "events.form4_compare_trusted",
    "events.form4_compare_decimals",
    "events.form4_compare_tolerance",
    "events.form4_compare_threshold",
}


def test_events_form4_compare_keys_default_report_only_and_stay_unfrozen() -> None:
    from tradepartner.backtest import frozen, hypothesis

    e = Settings(_env_file=None).events
    assert e.form4_compare_threshold is None
    assert e.form4_compare_decimals == 2
    assert e.form4_compare_trusted == {} and e.form4_compare_tolerance == {}
    assert _COMPARE_KEYS.isdisjoint(hypothesis.frozen_keys())
    assert _COMPARE_KEYS.isdisjoint(frozen.CANONICAL_EXCLUDED_KEYS)
    assert _COMPARE_KEYS.isdisjoint({k for k, _d, _v in frozen.FROZEN_KEY_DEFAULTS})


def test_events_form4_compare_keys_refuse_nonsense() -> None:
    for bad in (
        {"form4_compare_threshold": 0},
        {"form4_compare_threshold": 2},
        {"form4_compare_decimals": -1},
        {"form4_compare_decimals": 9},
        {"form4_compare_trusted": {"price": "both"}},
        {"form4_compare_trusted": {"nope": "xml"}},
        {"form4_compare_tolerance": {"filer_cik": 1}},
        {"form4_compare_tolerance": {"price": -1}},
    ):
        with pytest.raises(ValueError):
            Settings(_env_file=None, events=bad)


def test_events_form4_compare_threshold_refuses_a_field_trusted_to_bulk() -> None:
    """#2994: under the threshold a bulk-trusted field would be stored under the XML's
    provenance, so the pair is refused at load; either key alone still loads."""
    with pytest.raises(ValueError, match="trusted to the bulk set"):
        Settings(
            _env_file=None,
            events={"form4_compare_threshold": 0.5, "form4_compare_trusted": {"shares": "bulk"}},
        )
    Settings(_env_file=None, events={"form4_compare_trusted": {"shares": "bulk"}})
    Settings(_env_file=None, events={"form4_compare_threshold": 0.5})


def test_paper_execution_defaults_and_opg_cutoff() -> None:
    s = _settings()
    assert s.paper.execution == {}
    assert s.alpaca.opg_cutoff_minutes_before_open == 3


def test_opg_cutoff_below_two_refused() -> None:
    with pytest.raises(ValidationError):
        Settings(alpaca={"opg_cutoff_minutes_before_open": 1})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "entry",
    [
        {"buy_timing": "alternate"},
        {"buy_timing": "at_open", "alternate_start": "2026-11-23"},
        {"cash_sleeve_fraction": 0.11},
        {"cash_sleeve_fraction": -0.01},
        {"auction": "closing"},
        {"auction": "opening"},
    ],
)
def test_paper_execution_entry_refused(entry: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(paper={"execution": {"daily": entry}})  # type: ignore[arg-type]


def test_paper_execution_key_must_be_book_token() -> None:
    with pytest.raises(ValidationError, match="book tokens"):
        Settings(paper={"execution": {"da-ily": {}}})  # type: ignore[arg-type]


def test_paper_execution_valid_alternate_accepted() -> None:
    s = Settings(
        paper={  # type: ignore[arg-type]
            "execution": {
                "daily": {
                    "buy_timing": "alternate",
                    "alternate_start": "2026-11-23",
                    "cash_sleeve_fraction": 0.05,
                }
            }
        }
    )
    assert s.paper.execution["daily"].alternate_start == date(2026, 11, 23)


# --- #3331: shares, counts and the store path refuse nonsense ---


@pytest.mark.parametrize("value", [5, -0.1, 1.01])
def test_ingest_max_missing_share_is_a_share(value: float) -> None:
    with pytest.raises(ValidationError, match="max_missing_share"):
        Settings(_env_file=None, ingest={"max_missing_share": value})


@pytest.mark.parametrize("value", [-3, 0])
def test_universe_top_n_by_cap_is_positive(value: int) -> None:
    with pytest.raises(ValidationError, match="top_n_by_cap"):
        Settings(_env_file=None, universe={"top_n_by_cap": value})


@pytest.mark.parametrize("value", [1.5, -0.01])
def test_gap_count_share_threshold_is_a_share(value: float) -> None:
    with pytest.raises(ValidationError, match="count_share_threshold"):
        Settings(_env_file=None, gap={"count_share_threshold": value})


@pytest.mark.parametrize("value", ["", "   ", ":memory:", " :MEMORY: ", ":memory:paper"])
def test_store_path_refuses_blank_and_memory(value: str) -> None:
    with pytest.raises(ValidationError, match="path"):
        Settings(_env_file=None, store={"path": value})


def test_store_path_blank_from_env_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORE__PATH", "")
    with pytest.raises(ValidationError, match="path"):
        Settings(_env_file=None)


def test_repo_default_settings_still_load() -> None:
    settings = Settings(_env_file=None)
    assert settings.store.path
    assert settings.universe.top_n_by_cap > 0
    assert 0 <= settings.ingest.max_missing_share <= 1


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("universe", "liquidity_window", 0),
        ("universe", "min_price", -1),
        ("ingest", "settle_delay_minutes", -1),
        ("gap", "missing_tail_sessions", -1),
    ],
)
def test_other_counts_refuse_nonsense(section: str, key: str, value: int) -> None:
    with pytest.raises(ValidationError, match=key):
        Settings(_env_file=None, **{section: {key: value}})


# --- `irrx` family (backtest spec amendment 2026-11-16, #3504; T414) ---


def test_irrx_is_a_root_family() -> None:
    assert "irrx" in get_args(HypothesisFamily)
    assert FAMILY_PARENTS["irrx"] is None


def test_irrx_defaults() -> None:
    i = _settings().irrx
    assert (i.lookback_sessions, i.min_kept_sessions, i.announce_post_sessions) == (21, 15, 2)
    assert (i.event_form, i.event_item, i.event_coverage_sessions) == ("8-K", "2.02", 126)
    assert (i.dissemination_cutoff, i.industry_digits, i.min_industry_names) == ("17:30", 2, 5)
    assert (i.min_dollar_volume, i.adv_sessions, i.min_adv_bars) == (200000000.0, 63, 42)
    assert i.top_fraction == pytest.approx(0.20)
    assert i.weighting == "equal"
    assert i.signal_total_return is True


@pytest.mark.parametrize(
    "override",
    [
        {"unknown_key": 1},
        {"top_fraction": float("nan")},
        {"top_fraction": float("inf")},
        {"top_fraction": 0.0},
        {"top_fraction": 1.5},
        {"min_dollar_volume": float("inf")},
        {"min_dollar_volume": 0.0},
        {"weighting": "hold"},
        {"industry_digits": 4},
        {"industry_digits": 1},
        {"lookback_sessions": 0},
        {"lookback_sessions": 10},  # below min_kept_sessions (15)
        {"min_adv_bars": 64},  # above adv_sessions (63)
        {"dissemination_cutoff": "5:30pm"},
        {"dissemination_cutoff": "24:00"},
        {"event_form": ""},
    ],
)
def test_irrx_rejects_invalid_values(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, irrx=override)


def test_irrx_accepts_a_three_digit_industry_and_equal_bounds() -> None:
    i = Settings(
        _env_file=None,
        irrx={"industry_digits": 3, "lookback_sessions": 15, "min_adv_bars": 63},
    ).irrx
    assert i.industry_digits == 3


def test_irrx_keys_are_not_sweepable() -> None:
    assert not any(k.startswith("irrx.") for k in _settings().lab.sweepable_keys)
    assert not any(k.startswith("irrx.") for k in ALLOWED_AXIS_PREFIXES)


def test_env_example_names_irrx_keys() -> None:
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    text = env_example.read_text(encoding="utf-8")
    for name in Settings.model_fields["irrx"].annotation.model_fields:  # type: ignore[union-attr]
        assert f"IRRX__{name.upper()}=" in text, name


# --- #3589: env names that misspell a nested setting are refused ---------------------


def _env_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "t.env"
    path.write_text(text, encoding="utf-8")
    return path


# #3790: only `ALPACA_PAPER` or an unknown section warns; other settings are refused.


def test_single_underscore_spelling_of_a_risk_key_is_refused(tmp_path: Path) -> None:
    path = _env_file(tmp_path, "RISK_MAX_GROSS_EXPOSURE=0.4\n")
    with pytest.raises(ValueError) as exc:
        Settings(_env_file=path)
    message = str(exc.value)
    assert "RISK_MAX_GROSS_EXPOSURE" in message
    assert "RISK__MAX_GROSS_EXPOSURE" in message
    assert "0.4" not in message


def test_single_underscore_spelling_of_an_alpaca_key_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = _env_file(tmp_path, "ALPACA_PAPER=0.4\n")
    with caplog.at_level("WARNING"):
        Settings(_env_file=path)
    assert "ALPACA_PAPER" in caplog.text
    assert "ALPACA__PAPER" in caplog.text
    assert "0.4" not in caplog.text


def test_alpaca_paper_leftover_loads_and_warns_without_the_value(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = _env_file(tmp_path, "ALPACA_PAPER=sekrit-x\n")
    with caplog.at_level("WARNING"):
        settings = Settings(_env_file=path)
    assert settings.alpaca.paper is True
    assert "ALPACA_PAPER" in caplog.text
    assert "sekrit-x" not in caplog.text


def test_store_misspelling_is_still_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as exc:
        Settings(_env_file=_env_file(tmp_path, "STORE_PATH=/x/secret\n"))
    assert "STORE_PATH" in str(exc.value)
    assert "STORE__PATH" in str(exc.value)
    assert "/x/secret" not in str(exc.value)


def test_unknown_section_in_a_dotenv_key_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = _env_file(tmp_path, "FOO__BAR=0.3\n")
    with caplog.at_level("WARNING"):
        Settings(_env_file=path)
    assert "FOO__BAR" in caplog.text
    assert "0.3" not in caplog.text


def test_misspelt_key_in_process_environment_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("ALPACA_PAPER", "0.4")
    with caplog.at_level("WARNING"):
        Settings(_env_file=None)
    assert "ALPACA__PAPER" in caplog.text
    assert "0.4" not in caplog.text


def test_misspelt_store_key_in_process_environment_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STORE_PATH", "/x/secret")
    with pytest.raises(ValueError) as exc:
        Settings(_env_file=None)
    assert "STORE__PATH" in str(exc.value)
    assert "/x/secret" not in str(exc.value)


def test_a_refused_store_name_is_named_alongside_warned_ones(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = _env_file(tmp_path, "ALPACA_PAPER=0.4\nSTORE_PATH=/x/secret\n")
    with caplog.at_level("WARNING"), pytest.raises(ValueError) as exc:
        Settings(_env_file=path)
    assert "STORE__PATH" in str(exc.value)
    assert "/x/secret" not in str(exc.value)
    assert "ALPACA_PAPER" in caplog.text


def test_legitimate_names_that_are_not_settings_fields_still_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _env_file(
        tmp_path,
        "ANTHROPIC_API_KEY=k\nALPACA_SANDBOX_API_KEY=k\nALPACA_SANDBOX_API_SECRET=s\n"
        "TRADEPARTNER_INVOKED_BY=scheduler\nALPACA_PAPER_BOOKS__DAILY__API_KEY=k\n"
        "ALPACA_PAPER_BOOKS__DAILY__API_SECRET=s\n",
    )
    monkeypatch.setenv("__CF_USER_TEXT_ENCODING", "0x1F5:0x0:0x0")
    assert Settings(_env_file=path).alpaca_paper_books["daily"] is not None


def test_env_example_loads_cleanly_with_every_line_uncommented(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    lines = []
    for raw in (root / ".env.example").read_text(encoding="utf-8").splitlines():
        body = raw.lstrip("# ").strip()
        name = body.split("=", 1)[0]
        if "=" in body and name and name == name.upper() and " " not in name:
            lines.append(body)
    assert any(line.startswith("STORE__") for line in lines)
    # The example's sample values need not all be valid settings; the rule under test
    # is only that no name in it is refused as misspelt.
    Settings._validate_no_misspelt_env_keys(_env_file(tmp_path, "\n".join(lines) + "\n"))


def test_a_pasted_secret_line_without_equals_is_never_echoed(tmp_path: Path) -> None:
    path = _env_file(tmp_path, "sk-live__abc123secret\nSTORE_PATH=/x\n")
    with pytest.raises(ValueError) as exc:
        Settings(_env_file=path)
    assert "STORE_PATH" in str(exc.value)
    assert "SECRET" not in str(exc.value).upper()
    Settings(_env_file=_env_file(tmp_path, "sk-live__abc123secret\n"))


def test_misspelt_alpaca_feed_name_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as exc:
        Settings(_env_file=_env_file(tmp_path, "ALPACA_HISTORICAL_FEED=sip\n"))
    assert "ALPACA_HISTORICAL_FEED" in str(exc.value)
    assert "sip" not in str(exc.value)


def test_misspelt_cost_and_fill_names_are_refused(tmp_path: Path) -> None:
    """quant-auditor on #3791: a misspelt result-changing setting must not default."""
    for name in ("COSTS_PER_SIDE_BPS", "EXECUTION_FILL_PRICE"):
        with pytest.raises(ValueError) as exc:
            Settings(_env_file=_env_file(tmp_path, f"{name}=7\n"))
        assert name in str(exc.value)
        assert "=7" not in str(exc.value)
