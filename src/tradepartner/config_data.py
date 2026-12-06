"""Data-foundation config sections: calendar, store, ingest and rates (R1, issue #2512).

Moved verbatim from `tradepartner.config`, which re-exports every name here. This module
imports only `config_base`, never `tradepartner.config`.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from tradepartner.config_base import _ClosedConfig


class CalendarConfig(_ClosedConfig):
    """XNYS calendar bounds.

    Pinned explicitly rather than left to `exchange_calendars`' default
    sliding window (today - 20y .. today + 1y): an unpinned range rejects
    dates before ~2006 and drifts with the current date, breaking
    reproducibility for backtests over older history.
    """

    start: date = date(1990, 1, 1)
    end: date = date(2035, 12, 31)


# A DuckDB memory size (#1418): a number and one of the units DuckDB's
# `memory_limit` parser accepts (1000^i or 1024^i), any case.
_DUCKDB_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([KMGT]i?B)", re.IGNORECASE)


class StoreConfig(_ClosedConfig):
    """Point-in-time DuckDB store location and single-writer locking.

    `lock_retry_initial_delay_seconds`/`.lock_retry_max_delay_seconds` are
    not in the spec's "Config keys" list; added here (T4, PR #20 review)
    so `store.db.open_for_write`'s lock-acquisition backoff is a config
    value rather than a hardcoded constant, per CLAUDE.md's "Thresholds
    and limits come from config, never hardcoded." A minimal, deliberate
    exception to T4 touching only its own files (`docs/plans/data-
    foundation.md` T1 lists `config.py` as a T1 file) — see that PR's
    "Notes for reviewer" for why it was made here instead of deferred.

    `lock_retry_initial_delay_seconds` and `.lock_retry_max_delay_seconds`
    must each be strictly positive (a zero or negative delay is not a
    backoff) and `initial <= max`, or `open_for_write`'s backoff would
    never actually grow, or would grow from nothing.
    `lock_retry_seconds` may be zero (a caller that wants "fail
    immediately, no retry" is a legitimate choice) but not negative.

    `writer_lock_retry_seconds` (#2178) is the longer wait the scheduled writers
    (`paper run`, `paper kill`, `ingest`) use in place of `lock_retry_seconds`, so a
    reader that holds the store for a minute or two (a dashboard Data health render
    is ~86 s) is out-waited. The sells have ~85 min of window, but the buys start
    after `paper.sell_wait_seconds` (about 15 min before the window closes), so
    the wrapper re-checks the submit window before every submit and sends nothing
    once it has closed, however long a lock wait took.

    `memory_limit` and `threads` (#1418) cap DuckDB's memory and worker
    threads on every store connection (`store.db.configure_connection`).
    Both default to `None`, which sets nothing and keeps DuckDB's own
    default (80% of RAM, one thread per core), so behaviour is unchanged
    unless the owner sets them (`STORE__MEMORY_LIMIT`, `STORE__THREADS`).
    `memory_limit` is a DuckDB size string, a positive number and one of
    DuckDB's units (`KB`/`MB`/`GB`/`TB` or `KiB`/`MiB`/`GiB`/`TiB`, any
    case, e.g. `"6GB"`); `threads` is a positive integer.
    """

    path: str = Field(default="data/tradepartner.duckdb")
    lock_retry_seconds: int = Field(default=60, ge=0)
    writer_lock_retry_seconds: int = Field(default=300, ge=0)
    lock_retry_initial_delay_seconds: float = Field(default=0.05, gt=0)
    lock_retry_max_delay_seconds: float = Field(default=1.0, gt=0)
    memory_limit: str | None = None
    threads: int | None = Field(default=None, ge=1)
    pre_migration_backups_to_keep: int = Field(default=2, ge=1)
    backup_disk_margin_bytes: int = Field(default=1_000_000_000, ge=0)
    # #3625: the retention sweep removes what a crashed pre-migration backup left (the
    # files beside its partial manifest) only once the partial manifest is this old.
    orphan_backup_min_age_hours: int = Field(default=24, ge=1)
    # #3274: `decision data-release coverage` lists a security that lost more than this
    # many trading days across a release, and fails when more than this many are unmoved.
    release_max_lost_sessions: int = Field(default=5, ge=0)
    # Total unmoved sessions across all securities, including those below the
    # per-security reporting threshold.
    release_max_total_lost_sessions: int = Field(default=5, ge=0)
    # A lost bar counts as moved only to an id that gained the same bar (equal volume,
    # OHLC within this relative tolerance, with an absolute floor at price 1 so
    # sub-dollar and zero prices remain comparable at the same configured precision.
    release_move_price_tolerance: float = Field(default=1e-6, ge=0)
    # #3465: the precision an older stored bar may hold its prices at (Alpaca first
    # served SNTI/JTAI 2026-11-05 at 4 decimals, now at 5). A lost price on this grid
    # matches a newer one that truncates or rounds to it; None turns it off.
    release_move_price_decimals: int | None = Field(default=4, ge=0, le=8)

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        # `duckdb.connect("")` and ":memory:" open a throwaway in-memory DB, and
        # `Path("").exists()` is True, so a blank path would pass the missing check.
        if not value.strip() or value.strip().lower().startswith(":memory:"):
            raise ValueError(
                "path must be a file path, not blank or an in-memory ':memory:' name (#3331)"
            )
        return value

    @field_validator("memory_limit")
    @classmethod
    def _validate_memory_limit(cls, value: str | None) -> str | None:
        if value is None:
            return None
        match = _DUCKDB_SIZE_RE.fullmatch(value.strip())
        if match is None or float(match.group(1)) <= 0:
            raise ValueError(
                "memory_limit must be a positive DuckDB size: a number and one of "
                "KB, MB, GB, TB, KiB, MiB, GiB, TiB (e.g. '6GB')"
            )
        return f"{match.group(1)}{match.group(2)}"

    @model_validator(mode="after")
    def _validate_lock_retry_backoff_bounds(self) -> StoreConfig:
        if self.lock_retry_initial_delay_seconds > self.lock_retry_max_delay_seconds:
            raise ValueError(
                "lock_retry_initial_delay_seconds "
                f"({self.lock_retry_initial_delay_seconds}) must be <= "
                f"lock_retry_max_delay_seconds ({self.lock_retry_max_delay_seconds})"
            )
        return self


class MaintenanceConfig(_ClosedConfig):
    """`tradepartner maintain` batch, memory and disk budgets (data-processing v2 spec,
    "Config", #4035).

    Transport and budget settings, not derivation: none of them enters a digest.
    `duckdb_memory_limit` and `duckdb_temp_limit` are DuckDB size strings and
    `duckdb_threads` a positive integer, applied to every maintenance connection.
    Defined here by DP2; `Settings` gains the `maintenance` field with the first
    consumer (DP3+), which is why nothing reads it yet.
    """

    batch_ciks: int = Field(default=200, ge=1)
    batch_max_rows: int = Field(default=2_000_000, ge=1)
    batch_max_lock_seconds: float = Field(default=30.0, gt=0)
    batch_max_seconds: float = Field(default=120.0, gt=0)
    duckdb_memory_limit: str = "2GB"
    duckdb_threads: int = Field(default=4, ge=1)
    duckdb_temp_limit: str = "2GB"
    disk_headroom_gb: float = Field(default=2.0, ge=0)

    @field_validator("duckdb_memory_limit", "duckdb_temp_limit")
    @classmethod
    def _validate_size(cls, value: str) -> str:
        match = _DUCKDB_SIZE_RE.fullmatch(value.strip())
        if match is None or float(match.group(1)) <= 0:
            raise ValueError(
                "must be a positive DuckDB size: a number and one of "
                "KB, MB, GB, TB, KiB, MiB, GiB, TiB (e.g. '2GB')"
            )
        return f"{match.group(1)}{match.group(2)}"


class IngestConfig(_ClosedConfig):
    """Daily ingest staleness and reference-symbol settings."""

    settle_delay_minutes: int = Field(default=60, ge=0)
    reference_symbol: str = "SPY"
    # #2196: search only this many prior XNYS sessions for EDGAR-gap bars.
    edgar_gap_lookback_sessions: int = Field(default=5, ge=0, le=20)
    # Spec default, unmeasured. On SIP history a listed name should lack a bar only on a
    # halt or suspension; measure over ~20 real sessions and tighten (T3, #86).
    max_missing_share: float = Field(default=0.05, ge=0.0, le=1.0)
    # #796 (owner, option i a): a cap on the names a chunk reports instead of counting
    # (dark plus snapshot-only, as a share of the chunk's listed names), so a gradual
    # dropout that keeps `max_missing_share` under its limit still ends in a stale run.
    # 1.0 is off: the default is set from the backfill's measured baseline after T45b.
    max_dark_share: float = Field(default=1.0, ge=0.0, le=1.0)
    # Not in the spec's key list; added in T16 (safety-reviewer): an ingest run's stored
    # failure message is server-supplied text, capped so a large error page cannot fill
    # `ingestion_runs.message` and the page that shows it.
    max_message_chars: int = Field(default=2000, gt=0)
    # Added for #573: a failed run's message gets ` | at: <frames>` appended (file:line
    # in function, innermost first, across the `raise ... from` chain). `max_where_frames`
    # bounds how many frames are kept; `max_where_chars` bounds the whole message
    # (error text plus frames) before `max_message_chars`'s own cut, so a long frame
    # trail is itself truncated rather than crowding out the error text.
    max_where_frames: int = Field(default=8, gt=0)
    max_where_chars: int = Field(default=1500, gt=0)
    # #2197 (owner, warn don't refuse): `paper status` and the operations page show an
    # owner-visible line once this many sessions have closed since the last `ok` daily
    # EDGAR ingest run. Display only: paper keeps trading on the stale master.
    edgar_max_age_sessions: int = Field(default=3, ge=1, le=20)
    # #2454: free GB the store's disk must have for an ingest to start; below it the
    # ingest refuses before any write (clear message, exit 1, a /fail heartbeat for the
    # scheduled shape). 0 turns the check off. Run-time, same default as the paper floor.
    min_free_disk_gb: float = Field(default=5.0, ge=0)
    # #3551: a scheduled ingest waits up to this long (exponential backoff from the
    # initial delay) for these hosts to resolve before its sources start; on a timeout
    # it prints one line and runs anyway, so the sources fail with their own rows.
    # 0 turns the wait off.
    # #4153: the scheduled `ingest` (source all) runs prices, rates and the borrow
    # snapshot only. EDGAR (master, statements, SEC forms) runs as its own launchd job
    # after it (`scripts/launchd/com.tradepartner.edgar.plist`), so an EDGAR failure
    # or a slow night never holds or fails the price run. True restores the old
    # single job: EDGAR first, then prices.
    session_edgar: bool = False
    network_wait_seconds: float = Field(default=900, ge=0)
    network_wait_initial_delay_seconds: float = Field(default=5, gt=0)
    network_wait_hosts: list[str] = Field(
        default_factory=lambda: ["www.sec.gov", "data.alpaca.markets", "api.stlouisfed.org"]
    )
    # #4105: listings on these exchanges are fetched for bars like those on
    # `universe.exchanges` (`ingest._fetched`, daily ingest and backfill alike),
    # without joining the execution universe (rule 2) or the staleness denominator.
    # Their bars DO widen every reader of all priced names: the picks eligible set
    # (`picks.commands.eligible_rows`: pack, ledger, control draws) and the explore and
    # discovery screens. Default none, the behaviour before #4105: a venue
    # off ADR 0006's rule 2 list is fetched only once the owner turns it on, e.g.
    # `["CBOE_BZX", "NYSE_ARCA"]` (Cboe Global Markets itself lists on Cboe BZX).
    fetch_exchanges: list[str] = Field(default_factory=list)

    @field_validator("fetch_exchanges")
    @classmethod
    def _valid_fetch_exchanges(cls, value: list[str]) -> list[str]:
        if any(not name.strip() or name in ("OTC", "NONE") for name in value):
            raise ValueError(
                "ingest.fetch_exchanges takes exchange codes, never blank, OTC or NONE"
            )
        return value


class RatesConfig(_ClosedConfig):
    """FRED series and source-quality limits (data-foundation requirement 18)."""

    series: list[str] = Field(default_factory=lambda: ["DTB3"], min_length=1)
    max_stale_sessions: int = Field(default=3, ge=0)
    refetch_days: int = Field(default=10, gt=0)
    plausible_range_percent: list[float] = Field(default_factory=lambda: [-1.0, 25.0])
    # #1883: a full-vintage backfill is slow. Generous request timeout, bounded retry on
    # timeouts and 5xx (never 4xx) with exponential backoff. FRED rejects a query spanning
    # more than 2000 vintage dates (HTTP 400), so the real-time range is fetched in windows
    # of this many days (~260 vintage dates a year).
    fred_timeout_seconds: float = Field(default=60.0, gt=0.0, allow_inf_nan=False)
    fred_max_attempts: int = Field(default=4, ge=1)
    fred_backoff_seconds: float = Field(default=2.0, ge=0.0, allow_inf_nan=False)
    fred_vintage_window_days: int = Field(default=365, ge=1, le=1000)

    @field_validator("series")
    @classmethod
    def _valid_series(cls, value: list[str]) -> list[str]:
        if any(not name.strip() for name in value) or len(set(value)) != len(value):
            raise ValueError("rates.series must contain unique nonblank ids")
        return value

    @field_validator("plausible_range_percent")
    @classmethod
    def _valid_range(cls, value: list[float]) -> list[float]:
        if len(value) != 2 or not all(math.isfinite(x) for x in value) or value[0] >= value[1]:
            raise ValueError("rates.plausible_range_percent must be finite increasing bounds")
        return value


def _default_alpaca_assets_dir() -> str:
    """`data/alpaca_assets` (the borrow snapshot's raw keep, #1506 spec open
    question 17), anchored to the project root like `edgar.cache_dir`, so a
    scheduled run from another working directory keeps its files beside the
    store; gitignored by `data/*`."""
    return str(Path(__file__).resolve().parents[2] / "data" / "alpaca_assets")


def _parse_id_at_day(entry: str, what: str) -> tuple[str, date]:
    """`"<security_id>@<YYYY-MM-DD>"` as `(security_id, day)`; `what` names the
    list in the error. Raises `ValueError` on any other shape."""
    security_id, sep, day = entry.rpartition("@")
    if not sep or not security_id:
        raise ValueError(f"{what} {entry!r} is not '<security_id>@<YYYY-MM-DD>'")
    return security_id, date.fromisoformat(day)


def parse_accepted_jump(entry: str) -> tuple[str, date]:
    """`"<security_id>@<YYYY-MM-DD>"` (an `universe.accepted_price_jumps` entry) as
    `(security_id, session)`. Raises `ValueError` on any other shape."""
    return _parse_id_at_day(entry, "accepted price jump")


def parse_accepted_shares_fact(entry: str) -> tuple[str, date]:
    """`"<security_id>@<YYYY-MM-DD>"` (an `universe.accepted_shares_facts` entry)
    as `(security_id, as_of_date)`. Raises `ValueError` on any other shape."""
    return _parse_id_at_day(entry, "accepted shares fact")


def parse_accepted_same_day_pair(entry: str) -> tuple[str, date]:
    """`"<security_id>@<YYYY-MM-DD>"` (an `universe.accepted_same_day_pairs`
    entry) as `(security_id, valid_from)`. Raises `ValueError` on any other
    shape."""
    return _parse_id_at_day(entry, "accepted same-day pair")


#: `classifications.issuer_class` tags (`store.classify.ISSUER_CLASSES`, #3076).
IssuerClass = Literal["spac", "bdc", "mlp", "foreign"]
_DEFAULT_EXCLUDED_ISSUER_CLASSES: tuple[IssuerClass, ...] = ("bdc", "foreign", "mlp")


class UniverseConfig(_ClosedConfig):
    """ADR 0006 universe-construction thresholds, rules 1-8, in order."""

    security_types: list[str] = Field(default_factory=lambda: ["common"])
    # Rule 2. TXSE (Texas Stock Exchange) joined 2026-11-14 (ADR 0006 amendment, #3384).
    exchanges: list[str] = Field(
        default_factory=lambda: ["NYSE", "NASDAQ", "NYSE_AMERICAN", "TXSE"]
    )
    # Rule 3, a per-hypothesis choice; default none (ADR 0006 amendment 2026-10-11,
    # #1540). Frozen in each registration (guard a); shape-checked below.
    exclude_sic_ranges: tuple[tuple[int, int], ...] = ()
    # Rule 1's issuer classes (#3076, #3053 item 6): a security whose latest
    # classification's `issuer_class` (`store.classify`, "Issuer class") is listed fails
    # rule 1 whatever its `security_type`. A per-hypothesis choice: BDCs, MLPs and
    # foreign filers are out of the default common-stock universe. The frozen-key table
    # default is `[]` (`backtest/frozen.py`), the rule before #3076, so a registration
    # stored without the key runs as it always did; a new registration freezes this
    # live value. Stored sorted and without duplicates, so one set hashes one way.
    exclude_issuer_classes: list[IssuerClass] = Field(
        default_factory=lambda: list(_DEFAULT_EXCLUDED_ISSUER_CLASSES)
    )
    min_price: float = Field(default=5, ge=0)
    # On since T3 (#84): historical bars come from the consolidated SIP feed, so the
    # 20-session median dollar volume is a real liquidity measure (IEX-only volume,
    # ~2.5% of the tape, would not have been).
    liquidity_rule_enabled: bool = True
    min_median_dollar_volume: float = 5_000_000
    liquidity_window: int = Field(default=20, gt=0)
    min_history_months: int = 12
    max_shares_age_days: int = 400
    # Shares plausibility (#845), part of rule 7: a shares fact whose value over the
    # security's last accepted earlier fact (moved by the splits known at T between
    # the two `as_of_date`s) is above `max_shares_ratio` or below its inverse is
    # rejected, unless the owner lists it in `accepted_shares_facts` as
    # "<security_id>@<YYYY-MM-DD>" (its `as_of_date`); rules 7 and 8 then use the last
    # accepted fact, still subject to `max_shares_age_days`. `health` lists them all.
    max_shares_ratio: float = Field(default=100, gt=1, allow_inf_nan=False)
    accepted_shares_facts: list[str] = Field(default_factory=list)
    # Split dating (#3055), part of rule 7: a fact dated before a split's ex-date but
    # accepted on or after it, whose value over the last accepted fact (split-moved to its
    # own date) is closer to that split's ratio than to 1, already carries the split (SHW
    # 2021-03-31, TJX 2018-11-03). On, its value is divided by the ratio at its own
    # `as_of_date`, so rule 8's move gives back the filed count instead of applying the
    # split twice. Frozen at `false` (`backtest/frozen.py`), today's rule, so no stored
    # fingerprint moves; the flip repins the twin hashes and lands with the data sitting.
    shares_split_dating: bool = False
    top_n_by_cap: int = Field(default=1000, gt=0)
    # Rule 8's ranking (ADR 0023 D4, T212): `cap` is ADR 0006's market-cap rank (needs
    # rule 7's shares fact); `dollar_volume` ranks by median dollar volume from bars alone
    # and intersects with Alpaca's tradable assets as of T, for forward books. Frozen with
    # `universe.*`; a registered family keeps `cap` (`FROZEN_KEY_DEFAULTS`).
    rank_by: Literal["cap", "dollar_volume"] = "cap"
    # Price-quality gate (#787), part of rule 6: a close-to-close ratio between two
    # consecutive traded bars above `max_jump_ratio` or below `min_jump_ratio`, that no
    # split or dividend known at T explains, fails rule 6 while its session is in the
    # `min_history_months` window, unless the owner lists it in `accepted_price_jumps`
    # as "<security_id>@<YYYY-MM-DD>" (the jump's session). `health` lists every jump.
    max_jump_ratio: float = Field(default=2.5, gt=1, allow_inf_nan=False)
    min_jump_ratio: float = Field(default=0.4, gt=0, lt=1)
    accepted_price_jumps: list[str] = Field(default_factory=list)
    # Owner-accepted same-day listing pairs (#855), read only by `health`: a
    # same-start pair of different tickers that `non_overlapping_listings` would
    # fail (spec req 11, #822) passes when the owner lists it here as
    # "<security_id>@<YYYY-MM-DD>" (the pair's `valid_from`) after reviewing it.
    # `health` lists every accepted pair. Never changes universe membership.
    accepted_same_day_pairs: list[str] = Field(default_factory=list)

    @field_validator("accepted_price_jumps")
    @classmethod
    def _check_accepted_price_jumps(cls, value: list[str]) -> list[str]:
        for entry in value:
            parse_accepted_jump(entry)
        return value

    @field_validator("accepted_shares_facts")
    @classmethod
    def _check_accepted_shares_facts(cls, value: list[str]) -> list[str]:
        for entry in value:
            parse_accepted_shares_fact(entry)
        return value

    @field_validator("accepted_same_day_pairs")
    @classmethod
    def _check_accepted_same_day_pairs(cls, value: list[str]) -> list[str]:
        for entry in value:
            parse_accepted_same_day_pair(entry)
        return value

    @field_validator("exclude_issuer_classes")
    @classmethod
    def _sorted_issuer_classes(cls, value: list[IssuerClass]) -> list[IssuerClass]:
        return sorted(set(value))

    @field_validator("exclude_sic_ranges")
    @classmethod
    def _check_exclude_sic_ranges(
        cls, value: tuple[tuple[int, int], ...]
    ) -> tuple[tuple[int, int], ...]:
        for start, end in value:
            if start > end:
                raise ValueError(f"exclude_sic_ranges entry {start, end} has start > end")
        return value


class ProgressConfig(_ClosedConfig):
    """How often a running job refreshes its operator heartbeat."""

    interval_seconds: float = Field(default=30.0, gt=0)
    fetch_companies_per_tick: int = Field(default=100, ge=1)


class HealthConfig(_ClosedConfig):
    """Data-health thresholds (spec req 11), read only by `health`.

    `min_session_rows_share` (#1575) is the share of the previous session's
    `prices_daily` row count an XNYS session inside
    `universe.min_history_months` must hold, up to the latest stored session,
    for the `session_holes` rule to pass: a session with no row at all is
    always a hole, whatever this share says. The bar count moves with
    listings, delistings and ticker changes, so any positive value reports
    sessions that merely lost names; the default `0.0` reports only an empty
    session, which no listing change explains.
    """

    min_session_rows_share: float = Field(default=0.0, ge=0.0, le=1.0)
    # #3329: `health --check` fails once the store has no price bars or its last bar is
    # more than this many sessions before the last completed one, and any lag at all
    # fails unless it is the one session before tonight's scheduled ingest.
    max_stale_sessions: int = Field(default=0, ge=0)
    # #2454: `health` warns once the store's disk has less free space than this many GB,
    # well above `ingest.min_free_disk_gb` and `paper.min_free_disk_gb` so there is time
    # to act. 0 turns the warning off.
    warn_free_disk_gb: float = Field(default=15.0, ge=0)
    # #3940: `health --check` fails on an alert raised in the last `open_alert_days` days
    # that no `decision shakedown-note` has acknowledged, kinds in `open_alert_ignore_kinds`
    # aside (the paper run's routine per-run notes). 0 turns the rule off.
    open_alert_days: int = Field(default=3, ge=0, le=366)
    open_alert_ignore_kinds: tuple[str, ...] = ("skipped", "missing_candidate_bar")
    # #3055: the shares cap-jump review list (`universe.shares_cap_jumps`). A shares
    # fact's implied cap (its value x the raw close of the last traded bar at most
    # `shares_cap_close_days` before its `as_of_date`) out of line with both its
    # neighbours' by more than `shares_cap_jump_ratio` either way, or with the one
    # before it when it is the latest, is listed. Report only.
    shares_cap_jump_ratio: float = Field(default=2.0, gt=1, allow_inf_nan=False)
    shares_cap_close_days: int = Field(default=10, ge=0)
    # #3056: the close ratio across a bar gap of more than
    # `master.transfer_window_sessions` sessions on one security above which
    # `health` lists it in `spliced_series` (the ratio or its inverse). A
    # post-bankruptcy equity spliced onto the old company's id jumps ~100x
    # across the months it was off the exchange (GPOR, CBL, WW); 5, so a
    # five-fold move across a gap is reviewed. Report-only, never frozen.
    splice_max_price_ratio: float = Field(default=5.0, gt=1, allow_inf_nan=False)

    @field_validator("open_alert_ignore_kinds")
    @classmethod
    def _check_ignore_kinds(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for kind in value:
            if re.fullmatch(r"[a-z_]+", kind) is None:
                raise ValueError(f"open_alert_ignore_kinds: {kind!r} is not an alert kind name")
        return value


class BorrowConfig(_ClosedConfig):
    """The borrow-status snapshot (data-foundation spec req 19, amendment
    2026-10-11 #1506; ADR 0021): the daily `GET /v2/assets` ingest
    (`ingest --source alpaca_assets`) and its health block.

    `enabled` puts the snapshot last under `ingest --source all`; off, that
    run makes no assets request and writes nothing for it (an explicit
    `--source alpaca_assets` runs either way; T171d flips the default once the
    import and the first daily run have passed). `max_stale_sessions` is how
    many XNYS sessions the latest observation may trail the last completed
    session before `health` warns. `max_vanished_share` is the truncation
    guard: a snapshot that would mark more than this share of the stored
    present assets as vanished is refused with a failed run row and no table
    write. `raw_dir` (default `data/alpaca_assets` under the project root)
    keeps each daily payload gzipped in the recorder's file shape
    (`--import-dir` reads the same shape); empty turns the keep off.
    """

    enabled: bool = False
    max_stale_sessions: int = Field(default=2, ge=0)
    max_vanished_share: float = Field(default=0.05, ge=0.0, le=1.0)
    raw_dir: str = Field(default_factory=_default_alpaca_assets_dir)


_MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


class IndexCheckConfig(_ClosedConfig):
    """The known-answer index check (backtest spec amendment 2026-10-19, #1598).

    **Not frozen** and part of no hypothesis: the check is never a trial and no
    registered canonical set, fingerprint or hash includes these keys. `start_month`
    and `end_month` are the default window (the owner, 2026-10-12);
    `check_only_symbols` are benchmark series stored for the check alone, which no
    trial can read (`store.benchmarks.CHECK_ONLY_IDS`), so a symbol here may not also
    be in `benchmarks` (`Settings` refuses the overlap); `equal_benchmark` and
    `cap_benchmark` are the series the equal- and cap-weight books are compared with.
    `worst_months` months are listed per weighting, each with `names_per_month`
    names plus every name whose return is at least `extreme_name_return` (the first
    pass's 60 % screen).
    """

    start_month: str = Field(default="2019-08", pattern=_MONTH_PATTERN)
    end_month: str = Field(default="2026-09", pattern=_MONTH_PATTERN)
    check_only_symbols: list[str] = Field(default_factory=lambda: ["RSP"])
    equal_benchmark: str = Field(default="RSP", min_length=1)
    cap_benchmark: str = Field(default="SPY", min_length=1)
    worst_months: int = Field(default=10, ge=1)
    names_per_month: int = Field(default=5, ge=1)
    extreme_name_return: float = Field(default=0.60, gt=0.0)
    # #3077: `close-gap` flags a stored close this far (a fraction) from the official one.
    max_close_gap: float = Field(default=0.005, gt=0.0)

    @model_validator(mode="after")
    def _validate_window(self) -> IndexCheckConfig:
        if self.end_month < self.start_month:
            raise ValueError(
                f"index_check.end_month ({self.end_month}) must not be before "
                f"start_month ({self.start_month})"
            )
        return self


class OpenfigiConfig(_ClosedConfig):
    """Current types check; unset limits use documented keyed/keyless limits."""

    enabled: bool = False
    requests_per_window: int | None = Field(default=None, ge=1)
    window_seconds: float | None = Field(default=None, gt=0)
    jobs_per_request: int | None = Field(default=None, ge=1)
    max_disagreements: int | None = Field(default=None, ge=0)
    #: The identity cross-check's gate (plan T399, #3437): unset, it reports and
    #: fails nothing.
    max_identity_disagreements: int | None = Field(default=None, ge=0)
    #: Tries per mapping batch for a transport error, 5xx or 429 (#3543).
    max_attempts: int = Field(default=3, ge=1)
    #: Wait before retrying a transport error or 5xx: `backoff_seconds * 2**attempt`.
    backoff_seconds: float = Field(default=5.0, ge=0, allow_inf_nan=False)

    def limits(self, *, keyed: bool) -> tuple[int, float, int]:
        """Mapping API's documented defaults, bounded even when configured."""
        return (
            min(self.requests_per_window or 25, 25),
            max(self.window_seconds or (6 if keyed else 60), 6 if keyed else 60),
            min(self.jobs_per_request or (100 if keyed else 5), 100 if keyed else 5),
        )


class AdjustConfig(_ClosedConfig):
    """Price-adjustment rules for `store.asof.adjusted_prices_as_of`.

    `max_prior_close_gap_sessions` is not in the spec's "Config keys" list;
    added for issue #72. A dividend's factor `1 - amount / prior_close`
    takes `prior_close` from the latest bar known at T before the ex-date.
    That bar counts only if it is among the N XNYS sessions immediately
    before the ex-date (1 = the prior session itself); otherwise the
    dividend is left unapplied and reported by `dropped_dividends_as_of`,
    rather than sized against a close from weeks or years earlier. Must be
    positive: zero would drop every dividend.

    `max_dividend_to_prior_close` (#841, not in the spec's list either) is a
    sanity bound on the amount: a dividend at or above this share of its
    prior close is bad source data (Alpaca attached Carlyle's $25 preferred
    issue price to CG's common on 2017-09-13, a $22 stock), so it is left
    unapplied and `dropped_dividends_as_of` reports it as
    `implausible_amount`. The default `1.0` drops exactly the amounts that
    would make the factor zero or negative; a lower value also drops
    implausibly large ones below the close. In `(0, 1]`: above `1` such an
    amount would reach `LN()` again.
    """

    max_prior_close_gap_sessions: int = Field(default=5, gt=0)
    max_dividend_to_prior_close: float = Field(default=1.0, gt=0, le=1.0)
    apply_spin_offs: bool = False


class GapConfig(_ClosedConfig):
    """Survivorship-gap reporting thresholds."""

    missing_tail_sessions: int = Field(default=5, ge=0)
    count_share_threshold: float = Field(default=0.05, ge=0.0, le=1.0)
    # ADR 0003 amendment #1199: a live listing dark longer than this many sessions,
    # its last bar before the window, counts as ended at that bar for the gap only.
    stale_listing_sessions: int = Field(default=63, ge=0)


# --- The coverage check against a named reference (spec amendment 2026-10-11, #1541) ---

#: `CIK:TICKER[:FROM[:TO]]`: a 10-digit CIK (the fixture store's `CIK`-prefixed
#: spelling is accepted too), an upper-case ticker, then optional ISO dates; an
#: empty `FROM` means "from the first sample".
_REFERENCE_CIK = re.compile(r"(?:CIK)?\d{10}")
_REFERENCE_TICKER = re.compile(r"[A-Z0-9][A-Z0-9.\-/]*")


@dataclass(frozen=True)
class ReferenceName:
    """One `coverage.reference_names` entry: the sessions `first`..`last`
    (inclusive, `None` = unbounded) on which `cik` is expected in the universe
    under `ticker`."""

    cik: str
    ticker: str
    first: date | None
    last: date | None

    def covers(self, session: date) -> bool:
        """Whether the entry applies on `session`."""
        return (self.first is None or self.first <= session) and (
            self.last is None or session <= self.last
        )


def parse_reference_name(entry: str) -> ReferenceName:
    """`"CIK:TICKER[:FROM[:TO]]"` (a `coverage.reference_names` entry) as a
    `ReferenceName`. Raises `ValueError` on any other shape, on a `FROM` after
    its `TO`, and on an empty `TO` (leave it out instead)."""
    parts = entry.split(":")
    if not 2 <= len(parts) <= 4:
        raise ValueError(f"reference name {entry!r} is not 'CIK:TICKER[:FROM[:TO]]'")
    cik, ticker = parts[0], parts[1]
    if not _REFERENCE_CIK.fullmatch(cik):
        raise ValueError(f"reference name {entry!r}: CIK must be 10 digits")
    if not _REFERENCE_TICKER.fullmatch(ticker):
        raise ValueError(f"reference name {entry!r}: ticker must be upper-case")
    first = date.fromisoformat(parts[2]) if len(parts) > 2 and parts[2] else None
    if len(parts) == 4 and not parts[3]:
        raise ValueError(f"reference name {entry!r}: empty TO; leave it out")
    last = date.fromisoformat(parts[3]) if len(parts) == 4 else None
    if first is not None and last is not None and first > last:
        raise ValueError(f"reference name {entry!r}: FROM is after TO")
    return ReferenceName(cik=cik, ticker=ticker, first=first, last=last)


#: The default reference list (spec amendment 2026-10-11, #1541, item 3): large,
#: long-listed US common stocks, CIKs pinned from the SEC's
#: `company_tickers_exchange.json` fetched 2026-10-11, with the ticker and CIK
#: changes since `sample_from` split into windows from each filer's submissions:
#: Meta's `FB` until its 2022-06-09 rename to `META`; Exxon's holding-company
#: reorganisation (8-K12B 2026-07-01 under `0002115436`, the old registrant
#: `0000034088`'s 25-NSE 2026-07-02); P&G only until 2022-09-30 (spec open
#: question 4). The owner may edit it.
DEFAULT_REFERENCE_NAMES: tuple[str, ...] = (
    "0000320193:AAPL",
    "0000789019:MSFT",
    "0001018724:AMZN",
    "0001652044:GOOGL",
    "0001326801:FB::2022-06-08",
    "0001326801:META:2022-06-09",
    "0001067983:BRK.B",
    "0000200406:JNJ",
    "0000019617:JPM",
    "0000034088:XOM::2026-06-30",
    "0002115436:XOM:2026-07-01",
    "0000731766:UNH",
    "0001403161:V",
    "0000354950:HD",
    "0000093410:CVX",
    "0000310158:MRK",
    "0000021344:KO",
    "0000077476:PEP",
    "0000078003:PFE",
    "0000858877:CSCO",
    "0000104169:WMT",
    "0000070858:BAC",
    "0001744489:DIS",
    "0000097745:TMO",
    "0000051143:IBM",
    "0001551152:ABBV",
    "0000001800:ABT",
    "0000066740:MMM",
    "0000899051:ALL",
    "0000035527:FITB",
    "0000106640:WHR",
    "0000080424:PG::2022-09-30",
)


class CoverageConfig(_ClosedConfig):
    """`health`'s coverage check against a named reference (spec amendment
    2026-10-11, #1541, item 3; `health.coverage_reference`).

    `reference_names`: `CIK:TICKER[:FROM[:TO]]` entries, the sessions each
    applies on. `sample_months`: the calendar months (1-12) whose last XNYS
    session is sampled, from `sample_from` to the last completed session.
    `check_enabled`: off, the block is computed only on request (`health
    --coverage`, the page's button) and never fails `--check`; on, `health`
    computes it on every run and `--check` fails `coverage_reference_names`
    while a reference name is missing.

    `index_members` (#1682, T189b): the block also checks the S&P 500 answer
    key (plan T189's committed list, a check only, never a source) on each
    sample session. `index_max_missing`: unset (the default), the key's
    misses are reported and fail nothing; set, `health` computes the block on
    every run and `--check` fails `index_members_missing` while some sample
    session's misses exceed it (open question 30). Setting it with
    `index_members` off is refused: a gate that cannot run."""

    reference_names: list[str] = Field(
        default_factory=lambda: list(DEFAULT_REFERENCE_NAMES), min_length=1
    )
    sample_months: list[int] = Field(default_factory=lambda: [6, 12], min_length=1)
    sample_from: date = date(2019, 12, 31)
    check_enabled: bool = False
    index_members: bool = True
    index_max_missing: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _check_index_gate(self) -> CoverageConfig:
        if self.index_max_missing is not None and not self.index_members:
            raise ValueError("coverage.index_max_missing needs coverage.index_members on")
        return self

    @property
    def computed_by_default(self) -> bool:
        """Whether `health` computes the block on every run: while
        `check_enabled` is on or `index_max_missing` is set."""
        return self.check_enabled or self.index_max_missing is not None

    @field_validator("reference_names")
    @classmethod
    def _check_reference_names(cls, value: list[str]) -> list[str]:
        for entry in value:
            parse_reference_name(entry)
        return value

    @field_validator("sample_months")
    @classmethod
    def _check_sample_months(cls, value: list[int]) -> list[int]:
        if any(not 1 <= month <= 12 for month in value):
            raise ValueError("sample_months must be calendar months 1-12")
        if len(set(value)) != len(value):
            raise ValueError("sample_months must not repeat a month")
        return value

    def references(self) -> tuple[ReferenceName, ...]:
        """`reference_names`, parsed."""
        return tuple(parse_reference_name(entry) for entry in self.reference_names)


# The fields rule 5 compares between the bulk data set and the XML (Form4Transaction's
# names). Only the three numeric ones may carry a tolerance; the rest compare exactly.
FORM4_TOLERANCE_FIELDS: tuple[str, ...] = ("price", "shares", "shares_owned_after")
FORM4_COMPARE_FIELDS: tuple[str, ...] = (
    "issuer_cik",
    "filer_cik",
    "line_no",
    "is_director",
    "is_officer",
    "is_ten_percent_owner",
    "is_other",
    "transaction_date",
    "deemed_execution_date",
    "transaction_code",
    "acquired_disposed",
    *FORM4_TOLERANCE_FIELDS,
    "ownership_form",
    "security_title",
    "date_of_original_submission",
)


class EventsConfig(_ClosedConfig):
    """SEC ownership event forms (plan T305, spec amendment 2026-10-28, #2435).

    `sec_forms` is the list of 13D and Form 4 form names kept as events; it is NOT
    `master.issuer_forms` (an identity rule, in the frozen canonical set) and nothing
    here reaches master construction, the universe, prices, signals or any trial input.
    All three keys sit outside the frozen set (`tests/test_config.py` pins it).
    `sec_forms_enabled` gates collection (off: no event fetch, no row write);
    `sec_forms_read_enabled` gates the as-of reads and stays off until the owner records
    a clean week of `sec_forms_clock_suspect = 0` (#1382). Never empty.
    """

    sec_forms: list[Annotated[str, Field(min_length=1, pattern=r"\S")]] = Field(
        default_factory=lambda: [
            "SC 13D",
            "SC 13D/A",
            "SCHEDULE 13D",
            "SCHEDULE 13D/A",
            "4",
            "4/A",
        ],
        min_length=1,
    )
    sec_forms_enabled: bool = False
    sec_forms_read_enabled: bool = False
    # SEC forms collection (plan T305b, #2498 amendment). None of these is a frozen key.
    # `sec_forms_backfill_start`: the first filing date for Form 4 backfill and
    # every 13D scan, including daily runs.
    # `form4_xml_price_below`: an accession with a bulk price under it goes to XML (the
    # set rounds prices to 2 decimals). `form4_zero_price_xml_codes`: a 0.00 price counts
    # as under it only for these transaction codes (an award or gift reports 0 truly).
    # `form4_bulk_order_sample`: accessions per quarter fetched as XML to check
    # `NONDERIV_TRANS_SK` order (at most 1,000). `sec_forms_max_requests`: SEC requests per
    # backfill run (at most 200,000, five times the #2498 estimate). `form4_bulk_max_member_bytes`:
    # the largest uncompressed table member the bulk reader takes (refused above it).
    sec_forms_backfill_start: date = date(2016, 1, 1)
    form4_xml_price_below: Decimal = Field(default=Decimal("1.00"), gt=0)
    form4_zero_price_xml_codes: list[Annotated[str, Field(min_length=1, pattern=r"^\S+$")]] = Field(
        default_factory=lambda: ["P", "S"]
    )
    form4_bulk_order_sample: int = Field(default=20, gt=0, le=1_000)
    # A filer-entered transaction date is implausible only when it is impossible: before this
    # floor, or more than `form4_after_acceptance_days` after the New York acceptance day.
    # Late filings (dated years before acceptance, after the floor) stay readable (#2754).
    form4_min_transaction_date: date = Field(default=date(2000, 1, 1))
    form4_after_acceptance_days: int = Field(default=0, ge=0)
    form4_multi_owner_xml: bool = True
    sec_forms_max_requests: int = Field(default=40_000, gt=0, le=200_000)
    # #4096, the current step: the nightly reads the 13D and Form 4 filings of the last
    # `sec_forms_current_days` New York days (already-stored filings are skipped, so the
    # overlap only retries); the catch-up (`--sec-forms-since`) reaches at most
    # `sec_forms_catchup_max_days` back, one committed day at a time, and yields the store
    # to a quiet interval opening within `sec_forms_catchup_horizon_seconds` (or the
    # longest day so far). The history stays `--sec-forms-only`'s.
    sec_forms_current_days: int = Field(default=7, ge=1, le=92)
    sec_forms_catchup_max_days: int = Field(default=92, ge=1, le=366)
    sec_forms_catchup_horizon_seconds: float = Field(default=1800.0, gt=0, allow_inf_nan=False)
    form4_bulk_max_member_bytes: int = Field(default=1024**3, gt=0, le=8 * 1024**3)
    # Rule 5 per-field source comparison (plan T349, #2714, spec amendment 2026-10-31 item 6).
    # `form4_compare_trusted`: which source's row is stored on a disagreement, per shared
    # field ("xml" or "bulk"); a field left out is trusted to the XML. `form4_compare_decimals`:
    # the approved precision for price, shares and shares-owned-after (2, as the data set
    # rounds them). `form4_compare_tolerance`: extra absolute tolerance per rounded field after
    # rounding (default none). Identity, owner, line number and every other field are exact
    # and take no tolerance. `form4_compare_threshold`: the share of XML-fetched accessions
    # that may disagree; unset (None) reports only and keeps the order-sample refusal.
    # Once set (plan T351; needs the raw archive, which holds the review markers), the
    # `form4_bulk_order_sample` accessions are compared like any XML-fetched accession and
    # no longer block their quarter; the run fails when the share reaches the threshold.
    form4_compare_trusted: dict[str, Literal["xml", "bulk"]] = Field(default_factory=dict)
    form4_compare_decimals: int = Field(default=2, ge=0, le=8)
    form4_compare_tolerance: dict[str, Decimal] = Field(default_factory=dict)
    form4_compare_threshold: Decimal | None = Field(default=None, gt=0, le=1)

    @field_validator("form4_compare_trusted")
    @classmethod
    def _check_compare_trusted(
        cls, value: dict[str, Literal["xml", "bulk"]]
    ) -> dict[str, Literal["xml", "bulk"]]:
        unknown = sorted(set(value) - set(FORM4_COMPARE_FIELDS))
        if unknown:
            raise ValueError(f"form4_compare_trusted names unknown fields: {unknown}")
        return value

    @field_validator("form4_compare_tolerance")
    @classmethod
    def _check_compare_tolerance(cls, value: dict[str, Decimal]) -> dict[str, Decimal]:
        bad = sorted(set(value) - set(FORM4_TOLERANCE_FIELDS))
        if bad:
            raise ValueError(
                f"form4_compare_tolerance applies only to {sorted(FORM4_TOLERANCE_FIELDS)}: {bad}"
            )
        if any(not v.is_finite() or v < 0 for v in value.values()):
            raise ValueError("form4_compare_tolerance must be finite and not negative")
        return value

    @model_validator(mode="after")
    def _check_compare_bulk_trust(self) -> EventsConfig:
        # #2994: with the threshold set a bulk-trusted field's row would be stored as
        # `sec_form4_xml` under the XML body's hash, which no re-derive reproduces.
        bulk = sorted(n for n, src in self.form4_compare_trusted.items() if src == "bulk")
        if self.form4_compare_threshold is not None and bulk:
            raise ValueError(
                f"form4_compare_trusted has fields trusted to the bulk set {bulk}; with "
                "form4_compare_threshold set their rows would be stored under the XML's "
                "provenance (#2994)"
            )
        return self
