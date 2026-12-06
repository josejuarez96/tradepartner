"""Single-session ingest (spec reqs 1, 9, 10; plan T16).

`ingest_session(settings, prices=..., filings=...)` brings the store up to
the **expected session**: the calendar's last completed session at run time
minus `ingest.settle_delay_minutes` (`expected_session`). Sources run in
order, `edgar` then `alpaca` (the price side fetches the names the master
lists, read from the store as last committed), and every source runs whatever
an earlier one did (#2180, bar a locked store): a failed EDGAR chunk leaves the master as the last
good run wrote it, so the price side still ingests, and the run exits non-zero
if any source was not `ok`. The scheduled CLI job runs `all` without EDGAR
(`edgar=False`, `ingest.session_edgar` off, #4153): EDGAR is its own later job.
Rates run whatever an earlier source did, bar a locked store; the assets
snapshot still waits for all `ok`.

**One atomic chunk per source.** Each source is fetched before its write
transaction: EDGAR with no store connection open (a recording pass), the
price side after reading its names and action replay plan on short
read-only connections (#173). Then each source's rows are written inside one
`store.db.open_for_write` transaction, which retries the lock for
`store.lock_retry_seconds` and releases it when the chunk ends. A failure
anywhere in the chunk rolls all of it back; an earlier source's committed
chunk stands. A stale or failed source then gets **only** its
`ingestion_runs` row, written in a chunk of its own. A locked store gets no
row at all (there is no way to write one) and status `locked`.

**Staleness** (price side): stale if the bar for `ingest.reference_symbol`
is missing at the expected session, or if more than
`ingest.max_missing_share` of listed names lack one. Listed names are the
benchmarks and the common names on one of `universe.exchanges` whose
current listing at the session is `listed`, or `transferred` and not yet
ended. Delisted names whose `effective_on` is not past are still fetched
(their bars fix the listing's end) but not counted. A common name whose
current listing is `snapshot_static` and that has no bar is named in the
run message with its own count, not counted (#784); so is any other name
with no bar now or at the previous session in the store, unless it is a
benchmark or first listed on one of `universe.exchanges` this session (an
up-listing from OTC is a first listing), or the store has no bar at all at
the previous session. The names so reported (dark plus snapshot-only) make
the run stale when they are more than `ingest.max_dark_share` of the listed
names (#796). Before both, a listed name with no bar that is a *stale
listing* by the gap's rule (its last traded bar known at the read is more
than `gap.stale_listing_sessions` sessions before the reference symbol's
last traded bar so read, ADR 0003 amendment #1199, so a lapse in ingests
makes nothing stale) is named in the
message with its own count and left out of both shares and both sides
(#1234); never a benchmark or the reference symbol. The backfill does not
apply it.

**Catch-up** (#1572, from #1550). A successful daily run leaves
`prices_daily` holding every XNYS session from the store's first stored
bar through the run's expected session, so a session a failed run left
out (2026-10-08, the SIP 15-minute cap) is fetched by the next one
instead of leaving a hole that empties the universe (#1550). Before its
fetch the price side reads the store's stored sessions
(`_missed_sessions`) and asks for every one it lacks, in contiguous runs,
each session's bars stamped `bar_known_at` as every other bar is (no
look-ahead) and each request still bounded by `alpaca_raw`'s 15-minute SIP
window. The calendar, never weekdays, decides what a session is
(`calendar.all_sessions`). A store missing more than
`alpaca.max_catchup_sessions` sessions is a lapse this path must not paper
over: the run is `_Stale`, names the missing sessions and the
`ingest --source alpaca --backfill --since <first missed session>` command
that clears them, and writes only its run row. So does a caught-up
session that comes back thin: without the reference symbol's bar, or
with more than `ingest.max_missing_share` of the names counted at the
expected session (and holding a bar there) missing, since a thin session
would count as stored and never be fetched again. A name delisted inside
the gap is fetched for the missed sessions (its last bars), never for
the expected one. The run message names how many sessions it caught up
(`catch-up:`), so an operator can see the state of the hole in every run
row. The dark and stale-listing checks stay at the expected session; a
caught-up session's remaining per-name holes are the backfill's
`--fill-holes`, not this path's.

**Idempotent.** Builders and sources return full views; a row is written
only if it changes what an as-of read returns:

- *Current-value* rows (bars, corporate actions: the source reports its
  value now) follow `adapters.prices.revision_of`: first seen as stamped;
  unchanged is skipped; different is a new row at `known_at = ingested_at`,
  never back-dated, and an action keeps the stored `announced_at`.
  Actions are matched on their identity (#108, #181, `_add_actions`): the
  source's id when it gives one, so a re-dated action is a revision of one
  event, found across ex-dates. An id-less re-date (one stored key of a
  security and type gone from the window, one new key in it) and an id-less
  key gaining an id are each written as a cancel of the old key plus the new
  row, both at `ingested_at`. A key merely absent is never cancelled; the
  owner withdraws one with `action-retract` (#2092), and a later run never
  revives it with the same values (`_add_actions`).
- *Filed* rows (master, delistings, classifications, facts: `known_at` is a
  filing acceptance or fetch time) keep their `known_at` only when it is
  later than every stored row of their key and changes the view. Stored
  history is never rewritten: if the key's latest row still differs from
  the builder's latest (a restatement, a late filing, A -> B -> A), one row
  with the builder's latest values is stamped at `ingested_at`. A fact's
  filing accession is then made whole (`_refiled`, #258): `facts_as_of`
  serves only an accession's latest ingest, so when that no longer holds
  the builder's date set for it (A -> B -> A), the builder's pairs not
  written this run are re-inserted at `ingested_at`.

The price side fetches bars for the expected session and actions with
`ex_date` from the first of its month to it, so revisions within the month
are seen; the chunk cursor is the session. A revision to an earlier month's
action, or an action announced before its ex-date, is stored only once its
ex-date falls in a fetched window (or by the backfill, T17): never early,
but a live read can see less than a later backfill stamped at the same T.
The staleness denominator counts only common and benchmark listings, so a
preferred or note with no bar never makes a run stale.

**`ingested_at`** for the EDGAR chunk is read from `clock` after every
filing call has returned (the builders run twice over one recorded set of
answers: once to fetch, once to stamp), so a filing accepted while the run
is fetching is stored, not refused as look-ahead.

**Run messages** are stored with every configured secret value redacted,
control characters replaced and the length capped at
`ingest.max_message_chars`: an exception's text comes from a server. The
EDGAR message carries the adapter's unstamped-filing, unstamped-fact and
skipped-filer counts when the source exposes them (#172). A `failed` run's
message also names where the error was raised: `_with_frames` appends
` | at: <frames>` (file:line in function, innermost first, across the
`raise ... from` chain, paths relative to the package -- never a source
line or a local/argument value), itself bounded by `ingest.max_where_frames`
and `ingest.max_where_chars` so a long trail is cut, never the error text,
before the redaction and `max_message_chars` cut above (#573).

**Statement facts** (amendment 2026-10-03, #660; plan T77b), only while
`edgar.statement_facts_enabled` is on (off: no call, no row). The fetch pass
asks `statement_facts(cik)` for every issuer CIK, so the adapter fills its
per-CIK cache before the lock; `_Recorded` keeps only which CIKs were
filled, never the records. Under the lock the write phase asks again, one
CIK at a time (a cache read that adds nothing to the adapter's own
`statement_*` counts), and `statement_fact_rows` keeps the **first vintage**
of each `(fact_name, period_end, period_days)` key in acceptance order:
insert-or-skip against the CIK's stored keys, never `_add_rows`' revision
logic. A key is held while an unstamped carrier (`accepted_at = None`) has a
`filed` date on or before the stamped carrier's; a later differing value is
counted restated, an earlier-accepted one surfacing after its key was stored
is counted `statement_vintage_late`; a `gross_profit` the filing does not
carry is derived from its own stored `revenue` and `cost_of_revenue`
vintages at the filing's turn, unless the key is held or the filing's
`GrossProfit` is on the source's `statement_conflict_keys`. Each CIK's rows
go in one bulk insert, the frame's timestamps tz-checked once.
`rebuild_statement_facts` replaces per CIK in the same transaction (#2956):
a CIK's stored rows are deleted only once its read returned records, so a
CIK whose read is empty (its statement cache missing) keeps its rows and,
if it had any, is counted `rebuild_kept_empty_read` with its first CIKs
listed; rows of a CIK the run does not ask stay too. The counts go into
the run message as `statement_<name>: N` (`health.statement_counts`).

**Filing events** (amendment 2026-10-09, #1358; plan T164e), only while
`edgar.filing_events_enabled` is on (off, the default: no call, so no
request, no cache write and no row). The fetch pass asks `filing_events(cik)`
for every issuer CIK, full history every run as the filing index is
(`--since` does not limit it); `_Recorded` keeps only which CIKs were asked,
never the records. Under the lock the write phase asks again per CIK and
inserts-or-skips on `(cik, accession)` against the stored keys, one bulk
insert per CIK, `known_at = accepted_at` (never the index's filing date). A
form outside `edgar.event_forms` is never a row. A record accepted after the
run's clock is skipped and counted `filing_events_not_yet_known`, never
clamped and never fatal: `known_at = accepted_at` and `known_at <=
ingested_at` cannot both hold for it. `rebuild_filing_events` replaces per
CIK the same way (#2956), counted `rebuild_kept_empty_read`, and records
the counts before and after. The counts go into the run message as `filing_events_<name>: N`
(`health.filing_event_counts`), with the adapter's `unstamped`,
`items_missing` and `clock_suspect` counts where the source exposes them.

**Restamp** (#1382, plan T166b). A plain ingest never moves a stored
filing stamp: after the stamps cache is repaired, the builder's row at the
new stamp has the stored row's values, so the revision rule above skips it
and the row stays at the old `known_at`. `restamp` (CLI `ingest --source
edgar --restamp-from <manifest>`) moves those rows by UPDATE, never a delete
and re-insert, in the EDGAR chunk's transaction before the day's rows are
written, stamping the moves one microsecond before the run's instant so the
day's rows are a later ingest of a moved accession (#2968):
`restamp_from_manifest` has the matching rule, the refusals and the
paper-window abort. `restamp_window_ok` (#1497, T166e; CLI
`--restamp-window-earlier-ok <precheck.json>`) lets a late stamp inside an
open window move earlier to its SGML header time, under T166f's rule and
pre-check. A manifest may cover any subset of CIKs; a rerun finds
no row at its old stamps and moves nothing. `statement_facts` follow
through `rebuild_statement_facts`, `filing_events` through
`rebuild_filing_events`.

**Classification rebuild** (#1541, plan T182). Classifications are keyed
by `security_id` alone and a re-derive only ever adds a row at the run
(`_add_rows`, "Filed rows"), so a changed rule reaches no read before the
run. `rebuild_classifications` (CLI `ingest --source edgar
--rebuild-classifications`) first deletes every `classifications` row of
the securities the build derives (a stored security it no longer derives,
an owner-kept successor, and a CIK held for a refused restamp or failed
filings keep their rows), in the EDGAR chunk's transaction, then writes
the build's rows as they stand: each at the `known_at` the classification
first became knowable (`store.classify` timing), never the run. A dry
run rolls it back. The count goes into the run message as
`classifications_deleted: N`.

**Borrow status** (#1506, plan T171c; ADR 0021). Source `alpaca_assets`:
one unfiltered `GET /v2/assets` (`alpaca_raw.assets_all`) before the lock,
the payload kept under `borrow.raw_dir` unless that is empty, then one
transaction with the rows `adapters.borrow.snapshot_rows` returns and one
`ok` run row whose cursor is the fetch time and whose message carries the
`borrow_*` counts. `known_at` is the clock reading after the response and
`ingested_at` a later reading, so `known_at <= ingested_at` holds. No
staleness rule: the request succeeds, or only the failed run row is written.
Under `--source all` it runs after rates and only while `borrow.enabled` is on;
the independent SEC forms chunk follows it.
`import_assets` (`--import-dir`) applies the recorder's files the same way,
with no request, skipping any file at or before the latest observation (the
newest `ok` run cursor).
"""

from __future__ import annotations

import csv
import fcntl
import gc
import gzip
import hashlib
import json
import logging
import os
import re
import resource
import sys
import time
import traceback
import uuid
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import (
    Callable,
    Collection,
    Container,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
    Sized,
)
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

from tradepartner.progress import Progress

if TYPE_CHECKING:
    from tradepartner.adapters.edgar_raw import FetchedXml
    from tradepartner.adapters.edgar_source import EdgarFilingSource

import duckdb
import pyarrow as pa
from dateutil.relativedelta import relativedelta

from tradepartner.adapters.alpaca_raw import ASSETS_ENDPOINT, ASSETS_REQUEST, AssetsFetch
from tradepartner.adapters.borrow import (
    BorrowStatus,
    SnapshotOrderError,
    parse_assets,
    snapshot_rows,
)
from tradepartner.adapters.edgar import (
    SEC_FORMS_PARSER_VERSION,
    Form4Transaction,
    StatementConflict,
    duration_class,
)
from tradepartner.adapters.edgar_insider_bulk import InsiderBulk
from tradepartner.adapters.filings import (
    CompanySnapshotEntry,
    CoverPage,
    DelistingFiling,
    ExchangeTransferRegistration,
    FactRecord,
    FilenameListing,
    FilingEvent,
    FilingHeader,
    FilingIndexEntry,
    FilingSource,
    SecFormFiling,
    StatementFactRecord,
)
from tradepartner.adapters.form4_archive import (
    BULK_SOURCE,
    PROVENANCE_KEY,
    XML_SOURCE,
    RawInput,
    build_manifest,
    manifest_entry,
    message_digest,
    parse_manifest,
    prior_xml_hashes,
    quarter_message,
    recheck_verdict,
    rechecked_against,
    zip_changed,
)
from tradepartner.adapters.form4_bulk_route import (
    BULK_READER_VERSION,
    BulkRouteResult,
    Form4CompareThresholdError,
    Form4IndexRow,
    RequestBudgetStopped,
    Rule5,
    comparable,
    insider_zip_fetch,
    insider_zip_path,
    load_bulk_quarters,
    marker_entries,
    offending,
    order_check_path,
    request_budget,
    run_form4_bulk_route,
    unresolved_markers,
)
from tradepartner.adapters.form4_compare import Outcome, declaration_from
from tradepartner.adapters.form4_route import (
    Quarter,
    QuarterState,
    RequestCounts,
    Route,
    plan_requests,
    quarter_of,
    quarter_state,
    route_accession,
    rows_agree,
)
from tradepartner.adapters.openfigi import FigiType, parse_mapping
from tradepartner.adapters.openfigi_raw import OpenfigiPartialError, map_tickers
from tradepartner.adapters.prices import (
    ActionsReport,
    ActionType,
    Bar,
    CorporateAction,
    Merger,
    PriceSource,
    SymbolChange,
    spinoff_known_at_floor,
)
from tradepartner.adapters.rates import RateObservation, RateSource, rate_known_at
from tradepartner.adapters.stamp_repair import (
    MANIFEST_COLUMNS,
    ManifestRow,
    in_window_change_allowed,
)
from tradepartner.calendar import (
    all_sessions,
    last_completed_session,
    next_session,
    previous_session,
)
from tradepartner.config import Settings, clean_message
from tradepartner.diskfloor import ingest_floor_refusal
from tradepartner.gap import stale_listings_at
from tradepartner.ingest_status import FAILED as FAILED
from tradepartner.ingest_status import LOCKED as LOCKED
from tradepartner.ingest_status import MODE as MODE
from tradepartner.ingest_status import OK as OK
from tradepartner.ingest_status import PRICE_SOURCE as PRICE_SOURCE
from tradepartner.ingest_status import STALE as STALE
from tradepartner.store import filing_index as stored_index
from tradepartner.store import raw_archive
from tradepartner.store.asof import ASSETS_SOURCE, _validate_t
from tradepartner.store.classify import (
    ClassificationBuild,
    build_classifications,
    classifications_as_of,
)
from tradepartner.store.db import (
    StoreLockedError,
    insert_row,
    open_for_write,
    open_read_only,
    utc_now,
)
from tradepartner.store.delistings import (
    _DEFAULT_EFFECTIVE_DAYS,
    DELISTED,
    LISTED,
    REREGISTRATION_FORMS,
    TRANSFERRED,
    build_delistings,
    listing_ends_as_of,
    reregistrations_by_cik,
    resolved_filings,
    transfer_listing_rows,
)
from tradepartner.store.filing_index import snapshot_id as index_snapshot_id
from tradepartner.store.listing_selection import prefer_current_listing
from tradepartner.store.master import (
    ChainCandidate,
    MasterBuild,
    RenameChange,
    _filing_index_for_forms,
    build_chains,
    build_master,
    chain_candidates,
    newest_listing_stamp,
    primary_security_id,
    record_snapshot_sightings,
    securities_as_of,
    security_cik,
    session_of,
    stored_rename_changes,
    stored_snapshot_history,
)
from tradepartner.store.master import (
    _held_ids as _master_held_ids,
)
from tradepartner.store.master import (
    write_chains as _write_chains,
)
from tradepartner.store.restamp_precheck import (
    PrecheckFile,
    crossed_instants,
    journal_high_water,
    load_precheck,
    read_instants,
    window_first_session,
)
from tradepartner.store.retracted_rows import unrestored_action_keys
from tradepartner.store.retraction import (
    carry_forward_underived,
    record_underived,
    split_kept,
    stored_underived,
    underived_as_of,
)
from tradepartner.store.schema import atomic, init_schema
from tradepartner.store.sec_forms import priced_ciks, security_ciks
from tradepartner.timeutil import ensure_tz_aware_utc
from tradepartner.universe import (
    SHARES_FACT,
    alpaca_listed_symbols,
    listed_on_alpaca,
    member_links_title,
    on_list_ids,
    on_universe_exchange,
)

_LOGGER = logging.getLogger(__name__)


def show_ingest_progress() -> None:
    """Print this module's progress messages (the Form 4 bulk route's, #2681) to stderr."""
    if not _LOGGER.handlers:
        _LOGGER.addHandler(logging.StreamHandler())
    _LOGGER.setLevel(logging.INFO)
    _LOGGER.propagate = False


ACTIONS_FILLED = "filled"
#: A run that did no work because another runner held its lease (the SEC forms
#: lock, #4058): recorded, never `ok`, and never a failure.
SKIPPED = "skipped"
ACTIONS_MODE = "actions"  # the actions backfill's run rows (#1676)
#: The run rows of `tradepartner action-retract` (#2092): a cancel stamped at
#: such a run's `started_at` is the owner's, and `_add_actions` keeps it.
ACTION_RETRACT_MODE = "action_retract"
SOURCES: tuple[str, ...] = ("edgar", PRICE_SOURCE, "fred")
OPENFIGI_SOURCE = "openfigi"  # explicit only: never add to SOURCES / all
#: The `openfigi_types` columns compared against the previous observation, in
#: `FigiType`'s own field order (`ticker` before it, `mapped` after), so the
#: comparison by name cannot drift from the dataclass (#1713 review).
_OPENFIGI_OBSERVATION_COLUMNS: tuple[str, ...] = (
    "ticker",
    *(f.name for f in fields(FigiType)),
    "mapped",
)


def ingest_openfigi(
    settings: Settings,
    *,
    clock: Callable[[], datetime] = utc_now,
    dry_run: bool = False,
    mapping: Callable[..., list[tuple[list[Any], datetime, datetime]]] = map_tickers,
) -> IngestResult:
    """Map current live, recently traded listings; append only changed observations.

    The set is every live listing on `universe.exchanges` with any bar in the last
    `universe.min_history_months` calendar months: wider than the universe's
    minimum-history rule (recent IPOs and thin names are in), which is fine for a
    check-only table. A name that stops mapping (or never maps) gets a
    `mapped = FALSE` row when that is a change; a per-job `error` writes nothing.
    """
    if not settings.openfigi.enabled:
        raise ValueError("OpenFIGI ingest is disabled")
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    session = last_completed_session(now)
    first_bar = session - relativedelta(months=settings.universe.min_history_months)
    prepared: list[tuple[str, str, str]] = []
    responses: list[tuple[list[Any], datetime, datetime]] = []
    unasked = [0]
    class_symbols = settings.alpaca.class_symbols

    def prepare() -> None:
        with open_read_only(settings) as conn:
            bars = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT security_id FROM prices_daily "
                    "WHERE session >= ? AND session <= ? AND known_at <= ?",
                    [first_bar, session, now],
                ).fetchall()
            }
            current: dict[str, dict[str, Any]] = {}
            for row in listing_ends_as_of(conn, now, settings).iter_rows(named=True):
                sid = row["security_id"]
                if row["valid_from"] > session:
                    continue
                old = current.get(sid)
                if prefer_current_listing(row, old, session):
                    current[sid] = row
            for sid, row in sorted(current.items()):
                status, end = row["status"], row["end_session"]
                live = status == LISTED or (
                    status == TRANSFERRED and (end is None or end >= session)
                )
                if live and row["exchange"] in settings.universe.exchanges and sid in bars:
                    ticker = row["ticker"]
                    # OpenFIGI's `TICKER` id spells a US class share with a slash
                    # (`BF/B`), the undotted form the spec names; `class_symbols`
                    # gives the dotted Alpaca symbol for an undotted NYSE master
                    # ticker (#1219), so a `BFB` or `BF.B` store ticker both land on
                    # `BF/B`.
                    undotted = class_symbols.get(ticker, ticker).replace(".", "/")
                    prepared.append((sid, ticker, undotted))
        try:
            responses.extend(
                mapping(
                    [job[2] for job in prepared],
                    settings.openfigi,
                    api_key=settings.openfigi_api_key,
                    clock=clock,
                )
            )
        except OpenfigiPartialError as err:
            # Keep the batches that finished; the names never asked get no row.
            if not err.completed:
                raise
            responses.extend(err.completed)
            unasked[0] = len(prepared) - sum(len(batch) for batch, _, _ in err.completed)

    def write(conn: duckdb.DuckDBPyConnection, _run_id: str) -> tuple[int, str]:
        count = unmapped = errors = 0
        offset = 0
        asked = len(prepared) - unasked[0]
        for payload, sent, received in responses:
            if (
                sent.tzinfo is None
                or received.tzinfo is None
                or sent.utcoffset() != timedelta(0)
                or received.utcoffset() != timedelta(0)
                or received <= sent
            ):
                raise ValueError("OpenFIGI response timestamps must be ordered UTC-aware instants")
            parsed = parse_mapping(payload)
            for job, item in zip(payload, parsed, strict=True):
                sid, ticker, _ = prepared[offset]
                offset += 1
                if isinstance(job, dict) and "error" in job:
                    errors += 1
                    continue
                if item is None:
                    unmapped += 1
                    blank = {f.name: "" for f in fields(FigiType)}
                    values = {"ticker": ticker, **blank, "mapped": False}
                else:
                    values = {"ticker": ticker, **asdict(item), "mapped": True}
                prior_row = conn.execute(
                    "SELECT "
                    + ", ".join((*_OPENFIGI_OBSERVATION_COLUMNS, "known_at"))
                    + " FROM openfigi_types "
                    "WHERE security_id = ? ORDER BY known_at DESC LIMIT 1",
                    [sid],
                ).fetchone()
                if prior_row is not None:
                    # `prior_row` is the compared columns plus `known_at`.
                    prior = dict(zip(_OPENFIGI_OBSERVATION_COLUMNS, prior_row[:-1], strict=True))
                    if all(prior[name] == value for name, value in values.items()):
                        continue
                    if received <= prior_row[-1]:
                        raise ValueError(
                            "OpenFIGI revision must be newer than the last observation"
                        )
                ingested = ensure_tz_aware_utc(clock(), field_name="clock()")
                insert_row(
                    conn,
                    "openfigi_types",
                    {
                        "security_id": sid,
                        **values,
                        "known_at": received,
                        "ingested_at": max(received, ingested),
                        "provenance": "openfigi",
                        "source": OPENFIGI_SOURCE,
                    },
                )
                count += 1
        if offset != asked:
            raise ValueError("OpenFIGI mapping response count does not match jobs")
        message = f"mapped={asked - unmapped - errors}; unmapped={unmapped}; errors={errors}"
        return (count, f"{message}; unasked={unasked[0]}" if unasked[0] else message)

    run = _run_source(
        OPENFIGI_SOURCE,
        write,
        settings,
        now,
        clock,
        session.isoformat(),
        dry_run,
        prepare=prepare,
        success_status=lambda: "partial" if unasked[0] else OK,
    )
    return IngestResult((run,))


#: XBRL concept requested from `FilingSource.facts` -> the store's `fact_name`.
FACT_NAMES: dict[str, str] = {"EntityCommonStockSharesOutstanding": SHARES_FACT}

Row = dict[str, Any]

_NEW_YORK = ZoneInfo("America/New_York")

#: Per table: the natural key an as-of read collapses on, and the value
#: columns whose change makes a new row.
_TABLES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "securities": (("security_id",), ("cik", "name", "benchmark", "retracted")),
    "listings": (
        ("security_id", "ticker", "exchange", "valid_from"),
        ("class_title", "retracted"),
    ),
    # `issuer_class` (#3076, schema 48): a tag change alone is a new row.
    "classifications": (("security_id",), ("sic", "security_type", "rule", "issuer_class")),
    "delistings": (
        ("security_id", "form", "class_title", "exchange", "filed_at"),
        ("effective_on",),
    ),
    "facts": (("security_id", "fact_name", "as_of_date", "class_member"), ("value",)),
    "prices_daily": (("security_id", "session"), ("open", "high", "low", "close", "volume")),
}

#: What makes an action row a new revision of its identity (`CorporateAction.same_values`).
#: A value column a builder row may leave out, and what it means then: a
#: master row is live unless a retraction says otherwise (#859).
_VALUE_DEFAULTS: dict[str, Any] = {"retracted": False, "issuer_class": None}

_ACTION_VALUES: tuple[str, ...] = ("action_type", "ex_date", "ratio_or_amount", "cancelled")


@dataclass(frozen=True)
class SourceRun:
    """One source's outcome; `rows_added` counts fact rows, not the run row."""

    source: str
    status: str
    rows_added: int
    chunk_cursor: str
    message: str


@dataclass(frozen=True)
class IngestResult:
    """Every source attempted, in order; every source runs, and the run is `ok` only if all were."""

    runs: tuple[SourceRun, ...]

    @property
    def ok(self) -> bool:
        """True when every run is `ok`; a `skipped` run (another runner held the
        lease) is recorded and shown by health, but is not a failure (#4058)."""
        return all(run.status in (OK, ACTIONS_FILLED, SKIPPED) for run in self.runs)

    @property
    def exit_code(self) -> int:
        """0 when every source is `ok`, else 1 (spec req 9: halts non-zero)."""
        return 0 if self.ok else 1


class _Stale(Exception):
    """The source is stale (spec req 10); its chunk is rolled back."""


class _IndexConflict(Exception):
    """The index snapshot changed between the fetch pass and writer lock."""


class _DryRun(Exception):
    """Raised to roll a dry-run chunk back after counting its rows."""

    def __init__(self, rows: int, message: str) -> None:
        super().__init__(message)
        self.rows = rows


def expected_session(now: datetime, settings: Settings) -> date:
    """The last session completed by `now` minus `ingest.settle_delay_minutes`."""
    now = ensure_tz_aware_utc(now, field_name="now")
    return last_completed_session(now - timedelta(minutes=settings.ingest.settle_delay_minutes))


@dataclass
class _RateFetch:
    """One series' fetched rows and source counters, bound to one chunk."""

    fetched: list[RateObservation] = field(default_factory=list)
    missing: int = 0
    latest_returned: RateObservation | None = None
    through: date | None = None


def ingest_rates(
    settings: Settings,
    rates: RateSource,
    *,
    since: date | None = None,
    clock: Callable[[], datetime] = utc_now,
    dry_run: bool = False,
) -> IngestResult:
    """Fetch and commit one atomic FRED chunk per configured series.

    A backfill can be repeated; a daily run requires an existing observation
    and extends its request window across any lapse. All stamps come from the
    published vintage date, and a future stamp is never written.
    """
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    today = now.astimezone(_NEW_YORK).date()
    expected = expected_session(now, settings)
    runs: list[SourceRun] = []
    for series in settings.rates.series:
        state = _RateFetch()

        def prepare(series: str = series, state: _RateFetch = state) -> None:
            if since is not None:
                window = since
            else:
                latest_stored: date | None = None
                if Path(settings.store.path).exists():
                    with _read(settings) as conn:
                        row = conn.execute(
                            "SELECT max(observation_date) FROM rates WHERE series = ?", [series]
                        ).fetchone()
                        latest_stored = row[0] if row is not None else None
                if latest_stored is None:
                    raise ValueError(
                        f"{series} has no stored rate; run ingest --source fred "
                        "--backfill --since YYYY-MM-DD first"
                    )
                window = min(
                    today - timedelta(days=settings.rates.refetch_days),
                    latest_stored + timedelta(days=1),
                )
            state.fetched = rates.observations(series, window, window)
            state.missing = rates.missing_values
            state.latest_returned = max(
                state.fetched,
                key=lambda row: (row.observation_date, row.vintage_date),
                default=None,
            )

        def write(
            conn: duckdb.DuckDBPyConnection,
            _run_id: str,
            series: str = series,
            state: _RateFetch = state,
        ) -> tuple[int, str]:
            if state.latest_returned is None:
                raise _Stale(
                    f"{series}: no observation returned; rates_missing_values={state.missing}"
                )
            sessions = all_sessions()
            lag = max(
                0,
                bisect_right(sessions, expected)
                - bisect_right(sessions, state.latest_returned.observation_date),
            )
            if since is None and lag > settings.rates.max_stale_sessions:
                raise _Stale(
                    f"{series}: latest observation {state.latest_returned.observation_date} is "
                    f"{lag} sessions behind {expected}; maximum "
                    f"{settings.rates.max_stale_sessions}"
                )
            stored_rows = conn.execute(
                "SELECT observation_date, value, known_at, vintage_date FROM rates "
                "WHERE series = ? ORDER BY observation_date, known_at",
                [series],
            ).fetchall()
            known_values = {
                (day, stamp): (value, vintage) for day, value, stamp, vintage in stored_rows
            }
            added = revisions = future = late = collisions = 0
            state.through = max((day for day, _, _, _ in stored_rows), default=None)
            by_stamp: dict[tuple[date, datetime], RateObservation] = {}
            for record in state.fetched:
                key = (record.observation_date, rate_known_at(record.vintage_date))
                previous = by_stamp.get(key)
                if previous is not None and previous.value != record.value:
                    collisions += 1
                if previous is None or record.vintage_date > previous.vintage_date:
                    by_stamp[key] = record
            for record in sorted(
                by_stamp.values(),
                key=lambda row: (
                    row.observation_date,
                    rate_known_at(row.vintage_date),
                    row.vintage_date,
                ),
            ):
                stamp = rate_known_at(record.vintage_date)
                if stamp > now:
                    future += 1
                    continue
                key = (record.observation_date, stamp)
                existing = known_values.get(key)
                if existing is not None:
                    if existing[0] != record.value:
                        collisions += 1
                    continue
                in_effect = max(
                    (
                        (known_stamp, value)
                        for (day, known_stamp), (value, _) in known_values.items()
                        if day == record.observation_date and known_stamp <= stamp
                    ),
                    default=None,
                )
                if in_effect is not None and in_effect[1] == record.value:
                    continue
                if any(day == record.observation_date for day, _ in known_values):
                    revisions += 1
                stamp_lag = max(
                    0, bisect_right(sessions, expected) - bisect_right(sessions, stamp.date())
                )
                if since is None and stamp_lag > settings.rates.max_stale_sessions:
                    late += 1
                insert_row(
                    conn,
                    "rates",
                    {
                        "series": record.series,
                        "observation_date": record.observation_date,
                        "value": record.value,
                        "vintage_date": record.vintage_date,
                        "known_at": stamp,
                        "ingested_at": now,
                        "source": rates.name,
                        "provenance": "release",
                    },
                )
                known_values[key] = (record.value, record.vintage_date)
                state.through = max(
                    state.through or record.observation_date, record.observation_date
                )
                added += 1
            message = (
                f"series={series}; rates_revisions={revisions}; rates_not_yet_known={future}; "
                f"rates_missing_values={state.missing}; rates_late_rows={late}; "
                f"rates_colliding_vintages={collisions}; "
                f"latest_observation={state.latest_returned.observation_date}; "
                f"latest_vintage={state.latest_returned.vintage_date}; stale_sessions={lag}"
            )
            return added, message

        def rate_cursor(series: str = series, state: _RateFetch = state) -> str:
            """Identify this series and its latest committed observation."""
            return f"rates;series={series};through={state.through or ''}"

        run = _run_source(
            "fred",
            write,
            settings,
            now,
            clock,
            rate_cursor,
            dry_run,
            mode="backfill" if since is not None else MODE,
            prepare=prepare,
        )
        runs.append(run)
        if run.status != OK:
            break
    return IngestResult(tuple(runs))


def rates_seeded(settings: Settings) -> bool:
    """Whether every configured series has a stored observation for daily ingest."""
    if not Path(settings.store.path).exists():
        return False
    with _read(settings) as conn:
        try:
            rows = conn.execute("SELECT DISTINCT series FROM rates").fetchall()
        except duckdb.CatalogException:
            return False
    return set(settings.rates.series) <= {str(row[0]) for row in rows}


def ingest_session(
    settings: Settings,
    *,
    prices: PriceSource,
    filings: FilingSource,
    rates: RateSource | None = None,
    source: str = "all",
    clock: Callable[[], datetime] = utc_now,
    dry_run: bool = False,
    rebuild_statement_facts: bool = False,
    rebuild_filing_events: bool = False,
    rebuild_classifications: bool = False,
    rebuild_index: bool = False,
    statement_backfill: bool = False,
    restamp: Sequence[ManifestRow] | None = None,
    on_restamp: Callable[[RestampResult], None] | None = None,
    restamp_window_ok: WindowEarlierOk | None = None,
    assets: Callable[[], AssetsFetch] | None = None,
    edgar: bool = True,
) -> IngestResult:
    """Ingest the expected session from `source` (`edgar`, `alpaca`, `fred`,
    `alpaca_assets` or `all`); see the module docstring. With `edgar` False
    (#4153, the scheduled job's `ingest.session_edgar`), `all` runs no EDGAR
    chunk and no SEC forms chunk: prices, rates and the snapshot only, so the
    result's status never depends on EDGAR, which runs as its own job. `clock` gives the
    run's instant, used for the expected session, `ingested_at` and the run
    row's times (the snapshot's `ingested_at` is a later reading). A dry
    run rolls every chunk back and writes no run row.
    `rebuild_statement_facts` (#660) deletes and re-ingests `statement_facts`
    in the EDGAR chunk's transaction; it needs the switch on and the EDGAR
    source (`ValueError` otherwise, before anything runs).
    `rebuild_filing_events` (#1358) does the same for `filing_events`, under
    the same two conditions on `edgar.filing_events_enabled`.
    `rebuild_classifications` (#1541, T182) deletes the build's securities'
    `classifications` rows and writes the build's (module docstring); it
    needs the EDGAR source (`ValueError` otherwise, before anything runs).
    `restamp` (#1382, T166b) moves the stored stamps a stamps-repair
    manifest repairs (`restamp_from_manifest`) in the EDGAR chunk's
    transaction, before that day's rows are written; it needs `source`
    `edgar`. `on_restamp` receives its `RestampResult` (after a dry run too,
    though nothing is kept). `restamp_window_ok` (#1497, T166e) is the
    pre-check that lets in-window corrections move (`restamp_from_manifest`);
    it needs `restamp`.
    `assets` (#1506, T171c) makes the borrow snapshot's one request
    (`alpaca_raw.assets_all`). `source="alpaca_assets"` runs only the
    snapshot, whatever `borrow.enabled` says (`ValueError` without `assets`).
    Under `all` the snapshot runs after rates, after every earlier source has
    committed `ok`, and only while `borrow.enabled` is on and `assets` is
    given (the CLI always gives it): off, no request is made and nothing is
    written for it. Under `all` rates run whatever an earlier source did, bar
    a locked store (#3552).
    `statement_backfill` (#2826, T365) runs only `statement_backfill_session`;
    it needs the edgar source and no other rebuild or restamp flag."""
    if statement_backfill:
        if source != "edgar":
            raise ValueError("statement_backfill needs the edgar source")
        if (
            rebuild_index
            or rebuild_statement_facts
            or rebuild_filing_events
            or rebuild_classifications
            or restamp is not None
        ):
            raise ValueError("statement_backfill cannot be combined with other rebuild flags")
        return statement_backfill_session(settings, filings, clock=clock, dry_run=dry_run)
    if restamp is not None and source != "edgar":
        raise ValueError("restamp needs the edgar source")
    if rebuild_index and source != "edgar":
        raise ValueError("rebuild_index needs the edgar source")
    if rebuild_index and (
        rebuild_statement_facts
        or rebuild_filing_events
        or rebuild_classifications
        or restamp is not None
    ):
        raise ValueError("rebuild_index cannot be combined with other rebuild or restamp flags")
    if restamp_window_ok is not None and restamp is None:
        raise ValueError("restamp_window_ok needs restamp")
    if source not in ("all", *SOURCES, ASSETS_SOURCE):
        raise ValueError(
            f"source must be 'all' or one of {(*SOURCES, ASSETS_SOURCE)}, got {source!r}"
        )
    if source == ASSETS_SOURCE:
        if assets is None:
            raise ValueError(f"the {ASSETS_SOURCE} source needs an assets fetch")
        if rebuild_statement_facts or rebuild_filing_events or rebuild_classifications:
            raise ValueError("the rebuild flags need the edgar source")
        return ingest_assets(settings, assets, clock=clock, dry_run=dry_run)
    # Under `all`: last, only while the switch is on (the CLI always passes the fetch).
    snapshot = assets if source == "all" and settings.borrow.enabled else None
    if source == "fred":
        if rates is None:
            raise ValueError("fred source requires a RateSource")
        return ingest_rates(settings, rates, clock=clock, dry_run=dry_run)
    if rebuild_statement_facts and not settings.edgar.statement_facts_enabled:
        raise ValueError(_REBUILD_NEEDS_SWITCH)
    if rebuild_statement_facts and source == "alpaca":
        raise ValueError("rebuild_statement_facts needs the edgar source")
    if rebuild_filing_events and not settings.edgar.filing_events_enabled:
        raise ValueError(_REBUILD_EVENTS_NEEDS_SWITCH)
    if rebuild_filing_events and source == "alpaca":
        raise ValueError("rebuild_filing_events needs the edgar source")
    if rebuild_classifications and source == "alpaca":
        raise ValueError("rebuild_classifications needs the edgar source")
    with_edgar = source == "edgar" or (source == "all" and edgar)
    if not with_edgar and (
        rebuild_statement_facts or rebuild_filing_events or rebuild_classifications
    ):
        raise ValueError("the rebuild flags need the edgar source")
    if rebuild_index:
        index_fenced: set[str] = set()
        with Progress("edgar_seed", settings) as progress:
            result = _rebuild_index_session(
                settings,
                filings,
                clock=clock,
                dry_run=dry_run,
                prices=prices,
                fenced_out=index_fenced,
                progress=progress,
            )
            if result.runs[-1].status != OK:
                progress.fail()
        if (
            settings.events.sec_forms_enabled
            and result.runs[0].source == "edgar"
            and result.runs[0].status != LOCKED
        ):
            now = ensure_tz_aware_utc(clock(), field_name="clock()")
            forms = _ingest_13d_chunk(
                settings,
                filings,
                now,
                clock,
                "rebuild_index",
                dry_run=dry_run,
                edgar_ok=result.runs[0].status == OK,
                fenced=frozenset(index_fenced),
                window=current_window(settings, now),
            )
            return IngestResult((*result.runs, forms))
        return result
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    cursor = expected_session(now, settings).isoformat()
    recorded = _Recorded(filings)
    indexed = settings.edgar.incremental_index and not (
        rebuild_index
        or rebuild_statement_facts
        or rebuild_filing_events
        or rebuild_classifications
        or restamp is not None
    )
    index_batches: dict[str, _IndexBatch] = {}
    work: dict[str, Callable[[duckdb.DuckDBPyConnection, str], tuple[int, str]]] = {
        "edgar": lambda conn, run_id: (
            _write_indexed_filings(
                conn,
                settings,
                recorded,
                index_batches["edgar"],
                clock,
                run_id,
                rebuild_statement_facts=rebuild_statement_facts,
                rebuild_filing_events=rebuild_filing_events,
                rebuild_classifications=rebuild_classifications,
                restamp=restamp,
                on_restamp=on_restamp,
                restamp_window_ok=restamp_window_ok,
            )
            if indexed
            else _ingest_filings(
                conn,
                settings,
                recorded,
                clock,
                run_id,
                rebuild_statement_facts=rebuild_statement_facts,
                rebuild_filing_events=rebuild_filing_events,
                rebuild_classifications=rebuild_classifications,
                restamp=restamp,
                on_restamp=on_restamp,
                restamp_window_ok=restamp_window_ok,
            )
        ),
        "alpaca": lambda conn, _run_id: _write_prices(conn, fetched["alpaca"]),
    }
    fetched: dict[str, _PriceFetch] = {}
    prepare: dict[str, Callable[[], object] | None] = {
        "edgar": lambda: (
            index_batches.update(
                edgar=_prepare_indexed_filings(settings, recorded, clock, dry_run=dry_run)
            )
            if indexed
            else _prefetch(recorded, settings, dry_run=dry_run)
        ),
        "alpaca": lambda: fetched.update(alpaca=_fetch_prices(settings, prices, now, clock)),
    }
    # T11h: `record_failures` (the failure policy's after-commit hook), edgar
    # only, read from the adapter under `_Recorded` -- a fixture source and
    # the alpaca chunk never have one.
    after_commit: dict[str, Callable[[], None] | None] = {
        "edgar": getattr(_unwrap(filings), "record_failures", None),
        "alpaca": None,
    }

    def recover_alpaca(exc: Exception) -> SourceRun | None:
        """Retry the ordinary daily chunk if optional gap data broke its write."""
        gap = fetched.get("alpaca")
        if dry_run or gap is None or not gap.gap_days:
            return None

        def prepare_daily() -> None:
            daily = _fetch_prices(settings, prices, now, clock, recover_gaps=False)
            notes = "; ".join(
                f"edgar-gap backfill skipped {day.isoformat()}: {type(exc).__name__}"
                for day in gap.gap_days
            )
            fetched["alpaca"] = replace(daily, message=f"{notes}; {daily.message}")

        return _run_source(
            "alpaca",
            work["alpaca"],
            settings,
            now,
            clock,
            cursor,
            dry_run,
            prepare=prepare_daily,
        )

    runs: list[SourceRun] = []
    if source == "all":
        order: tuple[str, ...] = ("edgar", "alpaca") if with_edgar else ("alpaca",)
    else:
        order = (source,)
    for name in order:
        try:
            run = _run_source(
                name,
                work[name],
                settings,
                now,
                clock,
                cursor,
                dry_run,
                prepare=prepare[name],
                after_commit=after_commit[name],
                recover=recover_alpaca if name == "alpaca" else None,
            )
        finally:
            if name == "edgar":
                # #2822: the write step's reopened index handle ends with the
                # chunk, so the alpaca chunk's read-only price read can open.
                release = getattr(_unwrap(filings), "release_index", None)
                if callable(release):
                    release()
        runs.append(run)
        # A locked price chunk means the store: the next would wait out the same lock.
        # A locked, failed or refused EDGAR chunk never stops the daily sources after
        # it; each acquires the store itself (#4058, data-processing v2 req 9).
        if run.status == LOCKED and name != "edgar":
            break
    daily_locked = any(run.status == LOCKED for run in runs if run.source != "edgar")
    if source == "all" and rates is not None and not daily_locked and rates_seeded(settings):
        runs.extend(ingest_rates(settings, rates, clock=clock, dry_run=dry_run).runs)
    if snapshot is not None and all(run.status == OK for run in runs):
        runs.append(_ingest_assets(settings, snapshot, now, clock, dry_run))
    if with_edgar and settings.events.sec_forms_enabled and not daily_locked:
        edgar_ok = next((run.status == OK for run in runs if run.source == "edgar"), False)
        runs.append(
            _ingest_13d_chunk(
                settings,
                filings,
                now,
                clock,
                cursor,
                dry_run=dry_run,
                edgar_ok=edgar_ok,
                fenced=recorded.fenced,
                window=current_window(settings, now),
            )
        )
    return IngestResult(tuple(runs))


def ingest_actions_backfill(
    settings: Settings,
    *,
    since: date,
    through: date | None = None,
    clock: Callable[[], datetime] = utc_now,
    dry_run: bool = False,
    scan: Callable[[Sequence[Any], date, date], Mapping[str, Any]] | None = None,
    name_changes_only: bool = False,
) -> IngestResult:
    """Scan spin-offs and name changes by process-date month, without symbols.

    Each month is an independent source chunk in mode ``actions``. A dry run
    fetches and reports each month while rolling its fact writes and run row
    back. The ordinary backfill resume cursor ignores this mode and status.

    With `name_changes_only` (#3054) only name changes are asked, from
    `alpaca.name_change_backfill_floor`: the stored changes are what lets a
    renamed security's pre-rename symbol carry its splits and dividends
    (`ListingResolver.action_alias`), and the spin-off and merger floor
    (`alpaca.actions_backfill_floor`) stays where it is.
    """
    from alpaca.data.enums import CorporateActionsType

    from tradepartner.adapters import alpaca_raw
    from tradepartner.adapters.alpaca_prices import parse_corporate_actions
    from tradepartner.backfill import month_windows
    from tradepartner.repair import store_resolver

    if isinstance(since, datetime) or not isinstance(since, date):
        raise TypeError("since must be a date")
    floor = (
        settings.alpaca.name_change_backfill_floor
        if name_changes_only
        else settings.alpaca.actions_backfill_floor
    )
    if since < floor:
        raise ValueError(
            f"actions backfill starts at {floor}; earlier symbol-less coverage is unknown"
        )
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    through = through or now.astimezone(_NEW_YORK).date()
    if isinstance(through, datetime) or not isinstance(through, date) or through < since:
        raise ValueError("through must be a date on or after since")
    fetch = scan or partial(alpaca_raw.corporate_actions_scan, settings=settings)
    types = (
        (CorporateActionsType.NAME_CHANGE,)
        if name_changes_only
        else (
            CorporateActionsType.SPIN_OFF,
            CorporateActionsType.NAME_CHANGE,
            CorporateActionsType.CASH_MERGER,
            CorporateActionsType.STOCK_MERGER,
            CorporateActionsType.STOCK_AND_CASH_MERGER,
        )
    )

    def run_month(first: date, last: date) -> SourceRun:
        prepared: dict[str, Any] = {}

        def prepare() -> None:
            with _read(settings) as conn:
                resolver = store_resolver(conn, now, settings)
            payload = fetch(types, first, last)
            prepared["parsed"] = parse_corporate_actions(
                payload,
                resolver.resolve,
                partial(resolver.lead, actions=True),
                process_start=first,
                process_end=last,
                lag_days=settings.alpaca.actions_process_lag_days,
                stock_rules=settings.alpaca,
                backdated=resolver.backdated,  # #3054
            )

        def write(conn: duckdb.DuckDBPyConnection, _run_id: str) -> tuple[int, str]:
            parsed = prepared["parsed"]
            stamp = ensure_tz_aware_utc(clock(), field_name="clock()")
            counts: dict[str, int] = {}
            added = _add_actions(
                conn, parsed.actions, (first, last), ingested_at=stamp, stats=counts
            )
            added += _add_symbol_changes(
                conn, parsed.symbol_changes, ingested_at=stamp, stats=counts
            )
            added += _add_mergers(conn, parsed.mergers, ingested_at=stamp, stats=counts)
            _count_merger_report(counts, parsed)
            counts["actions_unresolved"] = len(parsed.unresolved)
            counts["actions_self_spinoff"] = parsed.self_spinoff
            counts["actions_spinoff_revisions"] = parsed.spinoff_revisions
            counts["actions_spinoff_unordered"] = len(parsed.spinoff_unordered)
            counts["symbol_change_reused"] = parsed.symbol_change_reused
            counts["symbol_change_backdated"] = parsed.symbol_change_backdated
            counts["symbol_change_conflict"] = parsed.symbol_change_conflict
            message = "; ".join(f"{key}={value}" for key, value in sorted(counts.items()))
            return (
                added,
                f"{first}..{last}: {len(parsed.actions)} spin-off action(s), "
                f"{len(parsed.symbol_changes)} name change(s), "
                f"{len(parsed.mergers)} merger(s); {message}",
            )

        return _run_source(
            "alpaca",
            write,
            settings,
            now,
            clock,
            f"actions;since={since};through={last}",
            dry_run,
            mode=ACTIONS_MODE,
            prepare=prepare,
            success_status=ACTIONS_FILLED,
        )

    runs: list[SourceRun] = []
    for first, last in month_windows(since, through):
        run = run_month(first, last)
        runs.append(run)
        if run.status != ACTIONS_FILLED:
            break
    return IngestResult(tuple(runs))


def ingest_spinoff_backfill(
    settings: Settings,
    *,
    since: date,
    through: date | None = None,
    release: str | None = None,
    clock: Callable[[], datetime] = utc_now,
    dry_run: bool = False,
    fetch: Callable[[list[str], date, date], Mapping[str, Any]] | None = None,
) -> IngestResult:
    """Ask Alpaca for `spin_offs` per symbol, by calendar month (#3058).

    The symbol-less scan (`ingest_actions_backfill`) finds nothing before
    `alpaca.actions_backfill_floor` (the 2026-10-11 corpact probe), but the
    per-symbol request does (#101: GE -> WAB on 2019-02-25), and the bar
    backfill that asked per symbol for 2016 to 2020 ran before `spin_offs`
    was read (#1506). So each month asks the request the bar backfill makes
    (`backfill._window_names`: every security a bar of the month could land
    on) for the `spin_off` type alone, through `AlpacaPriceSource`
    (resolution, the child's `.WI` root, the kept-if-parent-or-child rule),
    and writes the spin-offs by `_add_actions`' rules (the #1712 floor, the
    revision rule; a row first seen is stamped at its own `known_at`, a
    replacement at the run). It asks for no split or dividend, so no other
    row is touched.

    `through` defaults to the day before the floor. A real run writes only
    inside the open data release `release` (it adds history before every
    registered trial's cutoff, so it moves the data vintage): checked before
    the first month and again under each month's write lock. A dry run
    fetches and reports each month while rolling its writes and run row back.
    Each month is an independent chunk in mode `actions` (status `filled`),
    which the ordinary backfill cursor ignores; a month that does not fill
    stops the run."""
    from alpaca.data.enums import CorporateActionsType

    from tradepartner.adapters import alpaca_raw
    from tradepartner.adapters.alpaca_prices import AlpacaPriceSource
    from tradepartner.backfill import _window_names, month_windows
    from tradepartner.repair import release_refusal, store_resolver

    if isinstance(since, datetime) or not isinstance(since, date):
        raise TypeError("since must be a date")
    floor = settings.alpaca.actions_backfill_floor
    through = through or floor - timedelta(days=1)
    if isinstance(through, datetime) or not isinstance(through, date) or through < since:
        raise ValueError("through must be a date on or after since")
    if not dry_run and (release is None or not release.strip()):
        raise ValueError("a spin-off backfill writes only inside a named data release")
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    if not dry_run:
        assert release is not None
        with _read(settings) as conn:
            if (why := release_refusal(conn, release)) is not None:
                raise ValueError(f"{why}; nothing written")
    ask = fetch or partial(
        alpaca_raw.corporate_actions, types=[CorporateActionsType.SPIN_OFF], settings=settings
    )

    def run_month(first: date, last: date) -> SourceRun:
        prepared: dict[str, Any] = {}

        def prepare() -> None:
            with _read(settings) as conn:
                resolver = store_resolver(conn, now, settings)
                ids = _window_names(conn, now, (first, last), settings, resolver)[0]
            source = AlpacaPriceSource(resolver, fetch_actions=ask, settings=settings)
            prepared["actions"] = [
                a
                for a in source.corporate_actions(ids, first, last)
                if a.action_type is ActionType.SPINOFF
            ]
            prepared["report"] = source.last_actions_report
            prepared["asked"] = len(ids)

        def write(conn: duckdb.DuckDBPyConnection, _run_id: str) -> tuple[int, str]:
            if not dry_run and release is not None and (why := release_refusal(conn, release)):
                raise ValueError(f"{why}; nothing written")
            actions = prepared["actions"]
            report = prepared["report"]
            stamp = ensure_tz_aware_utc(clock(), field_name="clock()")
            # A live split of a spin-off's parent on its ex-date is a spin-off
            # stored as a split that the reviewed list does not name (#3058,
            # quant-auditor): with spin-offs on, a trial would apply both. A dry
            # run names them; a real run writes nothing for the month.
            collisions = _split_spinoff_collisions(conn, actions)
            if collisions and not dry_run:
                raise ValueError(
                    f"{len(collisions)} live split row(s) on a spin-off's parent and ex-date, "
                    f"not on store/spinoff_splits.csv: {', '.join(collisions)}; review them first"
                )
            counts: dict[str, int] = {"split_spinoff_collisions": len(collisions)}
            added = _add_actions(conn, actions, (first, last), ingested_at=stamp, stats=counts)
            if report is not None:
                counts["actions_unresolved"] = len(report.unresolved)
                counts["actions_self_spinoff"] = report.self_spinoff
                counts["actions_spinoff_revisions"] = report.spinoff_revisions
                counts["actions_spinoff_unordered"] = len(report.spinoff_unordered)
                counts["spinoffs_unrequested"] = report.spinoffs_unrequested
                if report.malformed_categories:
                    raise ValueError(f"malformed {', '.join(report.malformed_categories)}")
            message = "; ".join(f"{key}={value}" for key, value in sorted(counts.items()))
            named = f"; collisions: {', '.join(collisions)}" if collisions else ""
            return (
                added,
                f"{first}..{last}: {len(actions)} spin-off action(s) of "
                f"{prepared['asked']} securities asked; {message}{named}",
            )

        return _run_source(
            "alpaca",
            write,
            settings,
            now,
            clock,
            f"spinoffs;since={since};through={last}",
            dry_run,
            mode=ACTIONS_MODE,
            prepare=prepare,
            success_status=ACTIONS_FILLED,
        )

    runs: list[SourceRun] = []
    for first, last in month_windows(since, through):
        run = run_month(first, last)
        runs.append(run)
        if run.status != ACTIONS_FILLED:
            break
    return IngestResult(tuple(runs))


def _split_spinoff_collisions(
    conn: duckdb.DuckDBPyConnection, actions: Sequence[CorporateAction]
) -> list[str]:
    """`"parent ex_date ratio"` of every live stored `split` (latest revision,
    not cancelled) of a spin-off's parent on the spin-off's ex-date (#3058)."""
    keys = sorted(
        {(a.source_action_id, a.ex_date) for a in actions if a.source_action_id is not None}
    )
    if not keys:
        return []
    found = conn.execute(
        "SELECT security_id, ex_date, ratio_or_amount FROM ("
        "  SELECT *, row_number() OVER (PARTITION BY security_id, source_action_id, "
        "    CASE WHEN source_action_id = '' THEN ex_date END ORDER BY known_at DESC) AS rn "
        "  FROM corporate_actions WHERE action_type = 'split' "
        "    AND security_id IN (SELECT unnest(?))) "
        "WHERE rn = 1 AND NOT cancelled ORDER BY security_id, ex_date",
        [sorted({parent for parent, _ in keys})],
    ).fetchall()
    wanted = set(keys)
    return [f"{sid} {ex} {ratio!r}" for sid, ex, ratio in found if (sid, ex) in wanted]


_FORM4_BACKFILL: ContextVar[bool] = ContextVar("form4_backfill", default=False)
#: Set while a dry-run chunk's `work` runs, so the Form 4 recorder keeps nothing (T348).
_DRY_RUN: ContextVar[bool] = ContextVar("dry_run", default=False)


def _run_source(
    name: str,
    work: Callable[[duckdb.DuckDBPyConnection, str], tuple[int, str]],
    settings: Settings,
    now: datetime,
    clock: Callable[[], datetime],
    cursor: str | Callable[[], str],
    dry_run: bool,
    mode: str = MODE,
    prepare: Callable[[], object] | None = None,
    after_commit: Callable[[], None] | None = None,
    success_status: str | Callable[[], str] = OK,
    recover: Callable[[Exception], SourceRun | None] | None = None,
) -> SourceRun:
    """One chunk: `prepare` (fetching, no store connection open), then
    `work` (given the run row's id) inside one write transaction with the
    run row, then -- only for a
    committed `ok`, non-dry run -- `after_commit` (T11h's `record_failures`),
    called outside the write transaction; an exception from it is appended
    to the returned message only, the committed run row never rewritten."""
    run_id = uuid.uuid4().hex

    def done() -> str:
        # A callable is read after `prepare`, so a run can end `partial` (#3543).
        return success_status() if callable(success_status) else success_status

    def outcome(status: str, rows: int, message: str) -> SourceRun:
        return SourceRun(
            name, status, rows, cursor() if callable(cursor) else cursor, _clean(message, settings)
        )

    try:
        if prepare is not None:
            prepare()
        with open_for_write(settings) as conn:
            init_schema(conn)
            token = _FORM4_BACKFILL.set(mode == "backfill" and name == "edgar")
            dry_token = _DRY_RUN.set(dry_run)
            try:
                rows, message = work(conn, run_id)
            finally:
                _DRY_RUN.reset(dry_token)
                _FORM4_BACKFILL.reset(token)
            if dry_run:
                raise _DryRun(rows, message)
            run = outcome(done(), rows, message)
            _write_run(conn, run_id, now, clock(), run, mode)
    except _DryRun as dry:
        return outcome(done(), dry.rows, f"dry run: {dry}")
    except StoreLockedError as exc:
        return outcome(LOCKED, 0, str(exc))
    except _IndexConflict as exc:
        # The snapshot may have been replaced by another writer. Do not add a
        # failure row that itself changes the version or masks the replacement.
        return outcome(FAILED, 0, str(exc))
    except _Stale as exc:
        run = outcome(STALE, 0, str(exc))
        return run if dry_run else _record_only(settings, run_id, now, clock, run, mode)
    except Exception as exc:  # any source or parse failure halts with a run row
        if recover is not None:
            try:
                if recovered := recover(exc):
                    return recovered
            except Exception as recovery_exc:
                exc = recovery_exc
        message = _with_frames(f"{type(exc).__name__}: {exc}", exc, settings)
        run = outcome(FAILED, 0, message)
        # A dry run writes no run row, failed or not.
        return run if dry_run else _record_only(settings, run_id, now, clock, run, mode)
    if after_commit is not None:
        try:
            after_commit()
        except Exception as exc:  # never rewrites the already-committed run row
            message = _clean(f"{run.message}; after_commit: {type(exc).__name__}: {exc}", settings)
            run = SourceRun(run.source, run.status, run.rows_added, run.chunk_cursor, message)
    return run


def _record_only(
    settings: Settings,
    run_id: str,
    now: datetime,
    clock: Callable[[], datetime],
    run: SourceRun,
    mode: str,
) -> SourceRun:
    """Write only `run`'s `ingestion_runs` row, in a chunk of its own (a
    stale or failed source); note in the message if the store is locked."""
    try:
        with open_for_write(settings) as conn:
            init_schema(conn)
            _write_run(conn, run_id, now, clock(), run, mode)
    except StoreLockedError as exc:
        message = _clean(f"{run.message}; run row: {exc}", settings)
        return SourceRun(run.source, run.status, 0, run.chunk_cursor, message)
    return run


_PACKAGE_ROOT = Path(__file__).resolve().parent


def _relative_path(filename: str) -> str:
    """`filename` relative to the `tradepartner` package root, or just its
    name when it falls outside the package (stdlib, a dependency, a test)."""
    try:
        return str(Path(filename).resolve().relative_to(_PACKAGE_ROOT))
    except ValueError:
        return Path(filename).name


def _next_in_chain(exc: BaseException) -> BaseException | None:
    """The next exception in `exc`'s chain for `_where`: the explicit
    `raise ... from cause`, else the implicit `__context__` unless a bare
    `raise ... from None` suppressed it."""
    if exc.__cause__ is not None:
        return exc.__cause__
    if exc.__suppress_context__:
        return None
    return exc.__context__


def _where(exc: BaseException, settings: Settings) -> str:
    """`file:line in function` for the innermost `ingest.max_where_frames`
    frames of `exc`'s traceback, continuing into its `__cause__`/
    `__context__` chain so a `raise ... from` keeps the original error's
    frames, joined by ` < `. Reads only a frame's filename, line number and
    function name -- never a source line, a local or an argument value."""
    limit = settings.ingest.max_where_frames
    frames: list[str] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(frames) < limit:
        seen.add(id(current))
        for summary in reversed(traceback.extract_tb(current.__traceback__)):
            frames.append(f"{_relative_path(summary.filename)}:{summary.lineno} in {summary.name}")
            if len(frames) >= limit:
                break
        current = _next_in_chain(current)
    return " < ".join(frames)


def _with_frames(message: str, exc: BaseException, settings: Settings) -> str:
    """`message` with ` | at: <frames>` appended for where `exc` was raised,
    the combined text bounded to `ingest.max_where_chars` by shortening the
    frame list -- never `message`, the error text -- before `_clean` applies
    its own, separate `max_message_chars` cut."""
    frames = _where(exc, settings)
    if not frames:
        return message
    budget = settings.ingest.max_where_chars - len(message) - len(" | at: ")
    if budget <= 0:
        return message
    return f"{message} | at: {frames[:budget]}"


#: The run row's message cleaning, shared with the EDGAR adapter's stored
#: failure messages so the two cannot drift (#629).
_clean = clean_message


def write_run(
    conn: duckdb.DuckDBPyConnection,
    run_id: str,
    started_at: datetime,
    finished_at: datetime,
    run: SourceRun,
    mode: str = MODE,
) -> None:
    """Record one source run on the caller's store connection."""
    insert_row(
        conn,
        "ingestion_runs",
        {
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "status": run.status,
            "source": run.source,
            "mode": mode,
            "rows_added": run.rows_added,
            "chunk_cursor": run.chunk_cursor,
            "message": run.message,
        },
    )


_write_run: Callable[..., None] = write_run


# --- the EDGAR chunk --------------------------------------------------------


#: `ingested_at` for the fetch pass: later than any record, so no builder refuses one.
_FETCH_PASS = datetime(9000, 1, 1, tzinfo=UTC)


class _Recorded(FilingSource):
    """`source`, with each answer recorded so a second build reads the same.
    Once `frozen` (after the fetch pass), a question not already answered
    raises instead of reaching the source, so no fetch runs under the lock."""

    def __init__(self, source: FilingSource) -> None:
        self._source = source
        self._answers: dict[tuple[Any, ...], Any] = {}
        #: #2927: the recorded full index, grouped by CIK, keyed to the answer it groups.
        self._index_by_cik: tuple[Any, dict[str, list[FilingIndexEntry]]] | None = None
        self._statement_filled: set[str] = set()  # #660: which CIKs, never the records
        self._events_asked: set[str] = set()  # #1358: which CIKs, never the records
        self.frozen = False
        #: CIKs whose filename answer is partial (#1597, T184b), read at the fetch pass.
        self.filename_incomplete_ciks: set[str] = set()
        self.limited_ciks: frozenset[str] | None = None
        self.benchmark_tickers: frozenset[str] = frozenset()
        #: #3550: the filing-rule reasons a fenced run committed past, and the CIKs
        #: fenced with the accessions behind them (both empty when nothing is fenced).
        self.fenced_reasons: tuple[str, ...] = ()
        self.fenced: frozenset[str] = frozenset()
        self.fenced_accessions = 0
        self.fenced_unmapped = 0

    def _ask(self, method: str, *args: Any) -> Any:
        key = (method, *(tuple(a) if isinstance(a, list) else a for a in args))
        if key not in self._answers:
            if self.frozen:
                raise RuntimeError(f"filing source asked {key!r} after the fetch pass")
            self._answers[key] = getattr(self._source, method)(*args)
        return self._answers[key]

    def filing_index(self, since: datetime | None = None) -> list[FilingIndexEntry]:
        if self.limited_ciks is not None:
            rows = [
                entry
                for cik in sorted(self.limited_ciks)
                for entry in self.filing_index_for_cik(cik)
                if since is None or entry.accepted_at >= since
            ]
            return sorted(rows, key=lambda e: (e.accepted_at, e.accession, e.cik))
        return list(self._ask("filing_index", since))

    def filing_index_for_cik(self, cik: str) -> list[FilingIndexEntry]:
        """Keep the source's bounded CIK query through the fetch-pass recorder."""
        if callable(getattr(self._source, "filing_index_for_cik", None)):
            return list(self._ask("filing_index_for_cik", cik))
        # #2927: the recorded full index grouped once, not a scan of it per CIK.
        entries = self._ask("filing_index", None)
        grouped = self._index_by_cik
        if grouped is None or grouped[0] is not entries:
            by_cik: dict[str, list[FilingIndexEntry]] = {}
            for entry in entries:
                by_cik.setdefault(entry.cik, []).append(entry)
            grouped = self._index_by_cik = (entries, by_cik)
        return list(grouped[1].get(cik, ()))

    def filing_index_for_forms(self, forms: Collection[str]) -> list[FilingIndexEntry]:
        """Keep cross-CIK form queries bounded and deterministic."""
        if callable(getattr(self._source, "filing_index_for_forms", None)):
            return list(self._ask("filing_index_for_forms", tuple(sorted(forms))))
        return [entry for entry in self._ask("filing_index", None) if entry.form in forms]

    def companies_snapshot(self) -> list[CompanySnapshotEntry]:
        rows = list(self._ask("companies_snapshot"))
        if self.limited_ciks is not None:
            rows = [
                row
                for row in rows
                if row.cik in self.limited_ciks or row.ticker in self.benchmark_tickers
            ]
        return rows

    def facts(self, cik: str, names: Sequence[str]) -> list[FactRecord]:
        return list(self._ask("facts", cik, list(names)))

    def filing_headers(self, cik: str, forms: Sequence[str]) -> list[FilingHeader]:
        return list(self._ask("filing_headers", cik, list(forms)))

    def cover_pages(self, cik: str) -> list[CoverPage]:
        return list(self._ask("cover_pages", cik))

    def delistings(self, since: datetime | None = None) -> list[DelistingFiling]:
        rows = list(self._ask("delistings", since))
        return (
            [row for row in rows if row.cik in self.limited_ciks]
            if self.limited_ciks is not None
            else rows
        )

    def transfer_registrations(
        self, filings: Sequence[DelistingFiling]
    ) -> list[ExchangeTransferRegistration]:
        """Record a bounded 8-A read alongside the Form 25 fetch pass."""
        if not callable(getattr(self._source, "transfer_registrations", None)):
            return []
        return list(self._ask("transfer_registrations", tuple(filings)))

    def filename_listings(self, cik: str) -> list[FilenameListing]:
        """Record the CIK's filename evidence in the fetch pass, before the lock."""
        records = list(self._ask("filename_listings", cik))
        if cik in getattr(self._source, "filename_incomplete_ciks", ()):
            self.filename_incomplete_ciks.add(cik)
        return records

    def statement_facts(self, cik: str) -> list[StatementFactRecord]:
        """Not memoized (#660, spec "Ingest"): the fetch pass's call fills
        the adapter's per-CIK cache and this proxy records only that `cik`
        was filled, never the records (the first load's 10^7 records would
        not fit). Every later call, the write phase's one per CIK under the
        lock included, goes to the source, which answers from that cache;
        once `frozen`, a CIK the pass did not fill raises."""
        if cik not in self._statement_filled:
            if self.frozen:
                raise RuntimeError(
                    f"filing source asked statement_facts({cik!r}) after the fetch pass"
                )
            records = self._source.statement_facts(cik)
            self._statement_filled.add(cik)
            return records
        return self._source.statement_facts(cik)

    def filing_events(self, cik: str) -> list[FilingEvent]:
        """Not memoized, as `statement_facts` (#1358): the fetch pass's call
        does the adapter's one refresh for `cik` and this proxy records only
        that `cik` was asked; the write phase's call under the lock reads the
        adapter's stamps file again. Once `frozen`, a CIK the pass did not
        ask raises."""
        if cik not in self._events_asked:
            if self.frozen:
                raise RuntimeError(
                    f"filing source asked filing_events({cik!r}) after the fetch pass"
                )
            records = self._source.filing_events(cik)
            self._events_asked.add(cik)
            return records
        return self._source.filing_events(cik)

    def sec_forms_13d(
        self,
        subjects: frozenset[str] | None = None,
        window: tuple[date, date | None] | None = None,
    ) -> list[SecFormFiling]:
        """Record the 13D discovery before the store write lock is acquired."""
        if window is None:
            return list(self._ask("sec_forms_13d", subjects))
        return list(self._ask("sec_forms_13d", subjects, window))


def _unwrap(filings: FilingSource) -> FilingSource:
    """The adapter under any number of `_Recorded` wrappers (T17's fetch
    pass, T11h's `after_commit`/`check_failures` reads)."""
    while isinstance(filings, _Recorded):
        filings = filings._source
    return filings


@dataclass(frozen=True)
class Unjudged:
    """What a master check must not judge after a fetch pass (#859): the
    CIKs with a filing that failed or was quarantined this run, and how many
    failures name no accession that maps to a CIK. A CIK whose filename
    fetch failed past the retries this run (#2932) is unjudged too."""

    ciks: frozenset[str]
    unmapped: int


def _unjudged_ciks(filings: FilingSource) -> Unjudged:
    """The CIKs whose filings the adapter under `filings` failed (T11h's
    pending failures) or skipped as quarantined this run, mapped to CIKs
    through the recorded full-history filing index; plus the failures it
    cannot map (FSN extraction failures, which name no accession, and any
    accession absent from the index). A source without the failure policy
    (the fixture) has none. `filings` must already have answered
    `filing_index(None)` (the fetch pass), so nothing is fetched here."""
    source = _unwrap(filings)
    pending: Mapping[str, Any] = getattr(source, "_pending_failures", {})
    accessions = set(pending) | set(getattr(source, "_quarantined_this_run", set()))
    unmapped = int(getattr(source, "_fsn_extraction_failures_this_run", 0))
    # #2932: a CIK failed closed on a filename fetch has no answer to judge.
    fetch_failed = set(getattr(source, "filename_fetch_failed_ciks", ()))
    fetch_failed |= set(getattr(source, "item_failed_ciks", ()))  # #3822
    if not accessions:
        return Unjudged(frozenset(fetch_failed), unmapped)
    by_accession = {entry.accession: entry.cik for entry in filings.filing_index(None)}
    ciks = {by_accession[a] for a in accessions if a in by_accession} | fetch_failed
    unmapped += sum(1 for a in accessions if a not in by_accession)
    return Unjudged(frozenset(ciks), unmapped)


def _prefetch(
    recorded: _Recorded, settings: Settings, *, dry_run: bool, progress: Progress | None = None
) -> None:
    """The EDGAR fetch pass: ask every filing question with no store connection open;
    then `check_failures()` (T11h), if the source under `recorded` has one,
    before the lock; then `recorded` answers only from what it holds.

    When `check_failures()` raises on a non-dry run, the source's
    `record_failed_check()` (if it has one) records the run's failures
    first, so they can be quarantined and `accepted` although the chunk
    never commits (#610 policy 2); the check's error is re-raised either
    way, and a dry run records nothing. `dry_run` has no default (#629), so
    a caller cannot record failures by leaving it out.

    Before `check_failures()`, the input-validation gate (#578): if the
    source exposes `validation_failures` (`edgar_validation`) and the pass
    recorded any parse failure, the run fails here with one bounded message
    naming the full list's file, before any store write, on a dry run too.
    `check_failures()` and `record_failed_check()` are then not called: a
    pass with absent inputs must not advance the per-document failure
    counts. If the pass itself raises after recording a parse failure (a
    later step can fail because an input was treated as absent), the gate
    still fails the run with the full list and names that error, so the
    error never hides the list."""
    try:
        _fetch_and_gate(recorded, settings, progress=progress)
    finally:
        # A full repair's index handle (#2822): no store handle outlives the pass.
        release = getattr(_unwrap(recorded), "release_index", None)
        if callable(release):
            release()
    fenced = _check_source_failures(
        _unwrap(recorded), dry_run=dry_run, fence=settings.edgar.fence_failed_filings
    )
    if fenced:
        recorded.fenced_reasons = fenced
        # This run's failed accessions only: an earlier day's stored failures
        # keep their CIKs' rows as stored already (#3550).
        recorded.fenced, recorded.fenced_accessions, recorded.fenced_unmapped = _fence_set(recorded)
    recorded.frozen = True


def _index_gate(settings: Settings) -> None:
    """Refuse an incremental read until an ok seed matches today's build rules."""
    if not Path(settings.store.path).exists():
        raise ValueError("EDGAR index has no completed seed; run --rebuild-index")
    with open_read_only(settings, retry=True) as conn:
        _index_gate_conn(conn, settings)


def _index_gate_conn(conn: duckdb.DuckDBPyConnection, settings: Settings) -> None:
    """The same fingerprint predicate, usable again under the writer lock."""
    from tradepartner.store.build_fingerprint import build_fingerprint

    if index_snapshot_id(conn) is None:
        raise ValueError("EDGAR index has no completed seed; run --rebuild-index")
    row = conn.execute(
        "SELECT message, rowid FROM ingestion_runs WHERE source = 'edgar_index' "
        "AND status = 'ok' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    partial = conn.execute(
        "SELECT max(rowid) FROM ingestion_runs WHERE source = 'edgar_index' "
        "AND mode = 'rebuild_index' AND status = 'partial'"
    ).fetchone()
    fingerprint = build_fingerprint(settings).hash
    if (
        row is None
        or f"rule_fingerprint: {fingerprint}" not in str(row[0])
        or (partial is not None and partial[0] is not None and partial[0] > row[1])
    ):
        raise ValueError("EDGAR index rules changed or seed incomplete; run --rebuild-index")


@dataclass(frozen=True)
class _IndexBatch:
    """A fetched index proposal and the store version it was based on."""

    snapshot: str | None
    writer_version: int | None
    proposal: Any
    files: tuple[tuple[str, datetime, int, str], ...]
    issuer_ciks: frozenset[str] = frozenset()
    touched: frozenset[str] = frozenset()
    rotation: frozenset[str] = frozenset()
    rotation_recorded: Any = None
    snapshot_values: Mapping[str, frozenset[tuple[str, str]]] = field(default_factory=dict)
    touch_cursor: Mapping[str, Any] = field(default_factory=dict)
    #: The writer's daily index recorder (plan T347); `None` with the archive off.
    provenance: _IndexProvenance | None = None


_DAILY_LINE = re.compile(rb"\b(\d{8})\s+edgar/data/(\d+)/([\d-]+)\.txt")


def _daily_listed(body: bytes) -> frozenset[tuple[str, str, str]]:
    """The (CIK without zeros, accession, YYYYMMDD filed date) a daily body lists."""
    return frozenset(
        (cik.decode(), accession.decode(), filed.decode())
        for filed, cik, accession in _DAILY_LINE.findall(body)
    )


class _IndexProvenance:
    """One `edgar_index` writer run's daily index retention and manifest (plan
    T347; spec amendment #2714 item 1).

    `keep` is the adapter's `daily_index_keeper`: it archives each daily file's
    cached body by SHA-256 before it is parsed, so a refused archive write fails
    the run before any derived row. A file whose body changes within the run is
    refused (rerun). The archive is write-only here: nothing reads it back.
    `finish`, under the writer's lock, enters every kept file and the
    `filing_index` rows each wrote, archives the manifest and fixes its digest
    before the run row cites it. A written row is entered under the daily file
    its `listed_on` names only if that body lists it (CIK, accession, filed
    date): a body kept this run, or, for a pending row stamped now, the cached
    body whose hash the store recorded and the archive holds. Any other row
    (a quarterly `form.idx` row, ADR 0028's snapshot exception, or a pending
    row first listed there) is left out and counted `index_unattributed`, so a
    re-derive refuses it. A dry run keeps and writes nothing and its message
    names no digest."""

    def __init__(self, settings: Settings, *, dry_run: bool) -> None:
        self.settings = settings
        self.dry_run = dry_run
        self.kept: dict[str, RawInput] = {}
        #: Each kept body's listed (CIK, accession, filed date), to check attribution.
        self.listed: dict[str, frozenset[tuple[str, str, str]]] = {}
        self.before: set[tuple[Any, ...]] = set()
        self.digest: str | None = None
        self.unattributed = 0

    @classmethod
    def start(cls, settings: Settings, *, dry_run: bool) -> _IndexProvenance | None:
        """A recorder, or `None` with the archive off."""
        return cls(settings, dry_run=dry_run) if raw_archive.archive_on(settings) else None

    def keep(self, file: Any, path: Path, body: bytes) -> None:
        """Archive one daily file's body before it is parsed."""
        from tradepartner.adapters import edgar_raw
        from tradepartner.adapters.daily_index import DAILY_PARSER_VERSION

        sha256 = hashlib.sha256(body).hexdigest()
        held = self.kept.get(file.path)
        if held is not None:
            if held.sha256 != sha256:
                raise RuntimeError(f"daily index {file.name} changed while it was read; rerun")
            return
        if not self.dry_run:
            raw_archive.archive_body(self.settings, body)
        url, fetched_at = edgar_raw.daily_index_fetch(path, sha256)
        self.kept[file.path] = RawInput(sha256, url, fetched_at, DAILY_PARSER_VERSION)
        self.listed[file.path] = _daily_listed(body)

    @staticmethod
    def _rows(conn: duckdb.DuckDBPyConnection, listings: Sequence[Any]) -> list[dict[str, Any]]:
        """The stored `filing_index` rows of the daily listings' accessions."""
        import pyarrow as pa

        keys = sorted({(r.cik, r.accession) for r in listings if r.is_daily})
        if not keys:
            return []
        conn.register(
            "_t347_keys", pa.Table.from_pylist([{"cik": c, "accession": a} for c, a in keys])
        )
        try:
            cursor = conn.execute(
                "SELECT f.* FROM filing_index f JOIN _t347_keys k "
                "ON f.cik = k.cik AND f.accession = k.accession"
            )
            columns = [item[0] for item in cursor.description]
            return [dict(zip(columns, values, strict=True)) for values in cursor.fetchall()]
        finally:
            conn.unregister("_t347_keys")

    def mark(self, conn: duckdb.DuckDBPyConnection, listings: Sequence[Any]) -> None:
        """Note the stored keys before the insert, so `finish` sees what it wrote."""
        rows = self._rows(conn, listings)
        self.before = {(r["cik"], r["accession"], r["known_at"]) for r in rows}

    def _earlier(self, conn: duckdb.DuckDBPyConnection, path: str) -> RawInput | None:
        """The body an earlier run read for `path`: its stored hash, if the local
        cache still holds those bytes and the archive holds that hash (a stat,
        never a read). Notes what it lists; `None` if any part is missing."""
        from tradepartner.adapters import daily_index as di
        from tradepartner.adapters import edgar_raw

        stored = conn.execute("SELECT sha256 FROM edgar_index_files WHERE path = ?", [path])
        found = stored.fetchone()
        day = di.file_date(path.rsplit("/", 1)[-1])
        cached = edgar_raw.daily_index_file_path(
            day.year, (day.month - 1) // 3 + 1, path.rsplit("/", 1)[-1], settings=self.settings
        )
        if found is None or not cached.is_file():
            return None
        body = cached.read_bytes()
        if hashlib.sha256(body).hexdigest() != found[0]:
            return None
        if not self.dry_run and not raw_archive.is_archived(self.settings, found[0]):
            return None
        self.listed[path] = _daily_listed(body)
        url, fetched_at = edgar_raw.daily_index_fetch(cached, found[0])
        return RawInput(found[0], url, fetched_at, di.DAILY_PARSER_VERSION)

    def finish(
        self,
        conn: duckdb.DuckDBPyConnection,
        listings: Sequence[Any],
        files: Sequence[tuple[str, datetime, int, str]],
        *,
        run_id: str,
        mode: str,
    ) -> str:
        """Write the run's manifest once and return its digest."""
        from tradepartner.adapters import daily_index as di

        recorded = {path: digest for path, _modified, _size, digest in files}
        for path, raw in self.kept.items():
            if recorded.get(path, raw.sha256) != raw.sha256:
                raise RuntimeError(f"daily index {path} changed after it was kept; rerun")
        daily = {(r.cik, r.accession, r.listed_on) for r in listings if r.is_daily}
        by_path: dict[str, list[dict[str, Any]]] = {path: [] for path in self.kept}
        earlier: dict[str, RawInput | None] = {}
        self.unattributed = 0
        for row in self._rows(conn, listings):
            if (row["cik"], row["accession"], row["known_at"]) in self.before:
                continue
            if (row["cik"], row["accession"], row["listed_on"]) not in daily:
                continue  # a quarterly form.idx row: the snapshot exception
            path = di.daily_path(row["listed_on"])
            if path not in self.kept and path not in earlier:
                earlier[path] = self._earlier(conn, path)
            listed = (str(int(row["cik"])), row["accession"], f"{row['filed_on']:%Y%m%d}")
            if (path in self.kept or earlier[path] is not None) and listed in self.listed[path]:
                by_path.setdefault(path, []).append(row)
            else:
                self.unattributed += 1
        entries = []
        for path, rows in sorted(by_path.items()):
            source_raw = self.kept.get(path) or earlier[path]
            assert source_raw is not None
            entries.append(
                di.index_entry(path=path, raw=source_raw, parsed=path in self.kept, rows=rows)
            )
        body = di.build_index_manifest(run_id=run_id, mode=mode, entries=entries)
        if self.dry_run:
            self.digest = None
        else:
            self.digest = raw_archive.archive_manifest(self.settings, body).sha256
        return self.digest or ""


def _index_quarters(first_year: int, now: datetime) -> tuple[tuple[int, int], ...]:
    eastern = now.astimezone(ZoneInfo("America/New_York"))
    return tuple(
        (year, quarter)
        for year in range(first_year, eastern.year + 1)
        for quarter in range(1, 5)
        if (year, quarter) <= (eastern.year, (eastern.month - 1) // 3 + 1)
    )


class _BufferedIndexCursor:
    """Results copied out of a short store read before any source fetch runs."""

    def __init__(self, rows: list[tuple[Any, ...]], description: Any) -> None:
        self._rows = rows
        self.description = description
        self._position = 0

    def fetchall(self) -> list[tuple[Any, ...]]:
        rows = self._rows[self._position :]
        self._position = len(self._rows)
        return rows

    def fetchone(self) -> tuple[Any, ...] | None:
        if self._position >= len(self._rows):
            return None
        row = self._rows[self._position]
        self._position += 1
        return row


@contextmanager
def _gc_paused() -> Iterator[None]:
    """Pause the cyclic collector for a pass that builds millions of acyclic rows,
    then restore it as found (#4009). Frees nothing early and changes no result."""
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


class _IndexReadProxy:
    """The T323a reader's connection interface, one bounded read per query."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def execute(self, sql: str, params: Sequence[object] | None = None) -> _BufferedIndexCursor:
        with open_read_only(self._settings, retry=True) as conn:
            cursor = conn.execute(sql, params or [])
            return _BufferedIndexCursor(cursor.fetchall(), cursor.description)


def _writer_version(conn: duckdb.DuckDBPyConnection) -> int | None:
    """Last run row; any intervening writer deliberately forces a fresh fetch."""
    row = conn.execute("SELECT max(rowid) FROM ingestion_runs").fetchone()
    return None if row is None or row[0] is None else int(row[0])


def _index_state(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    now: datetime,
    daily: tuple[Any, ...],
    quarterly: Mapping[tuple[int, int], tuple[str, date]],
    settled_listed_on: Mapping[tuple[int, int], date],
    *,
    candidate_accessions: frozenset[str] | None = None,
    candidate_ciks: frozenset[str] = frozenset(),
    reread_prefix: str | None = None,
) -> Any:
    """Read the four cursor tables and the issuer set on one store snapshot.

    ``reread_prefix`` drops the stored daily cursors under that path, so a
    ``--rebuild-index`` chunk reads every daily file of its quarter again under
    today's rules; T318's insert writes nothing for a row already stored."""
    from tradepartner.adapters.filings import IncrementalIndexState, PendingIndexRow

    columns = (
        "cik, accession, form, company_name, filed_on, accepted_at, listed_on, "
        "known_at, ingested_at, list_position"
    )
    if candidate_accessions is None:
        raw_rows = conn.execute(
            f"SELECT {columns} FROM filing_index WHERE known_at <= ?", [now]
        ).fetchall()
    else:
        # The adapter needs the history of listed accessions and the rows of a
        # new issuer's walk, not the store's entire 15M-row index. #2921: one
        # scan for both sets, not one per 500-accession chunk and per CIK.
        # The table is unique on (cik, accession, known_at), so no row repeats.
        raw_rows = conn.execute(
            f"SELECT {columns} FROM filing_index WHERE known_at <= ? AND ("
            "accession IN (SELECT unnest(?::VARCHAR[])) "
            "OR cik IN (SELECT unnest(?::VARCHAR[])))",
            [now, sorted(candidate_accessions), sorted(candidate_ciks)],
        ).fetchall()
    rows = tuple(stored_index.FilingRow(*row) for row in raw_rows)
    pending = tuple(
        PendingIndexRow(*row)
        for row in conn.execute(
            "SELECT cik, accession, form, company_name, filed_on, listed_on, list_position "
            "FROM filing_index_pending"
        ).fetchall()
    )
    filers: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {}
    for cik, first, last in conn.execute(
        "SELECT cik, first_quarter, last_quarter FROM edgar_filers"
    ).fetchall():
        filers[cik] = ((int(first[:4]), int(first[-1])), (int(last[:4]), int(last[-1])))
    cursors = {
        path: (
            last_modified.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S"),
            str(size),
        )
        for path, last_modified, size in conn.execute(
            "SELECT path, last_modified, size FROM edgar_index_files "
            "WHERE path LIKE 'daily-index/%'"
        ).fetchall()
        if reread_prefix is None or not path.startswith(reread_prefix)
    }
    issuer_forms = sorted(set(settings.master.issuer_forms) - {"25", "25-NSE"})
    placeholders = ", ".join("?" for _ in issuer_forms)
    issuers = {
        cik
        for (cik,) in conn.execute(
            f"SELECT DISTINCT cik FROM filing_index WHERE form IN ({placeholders}) "
            "AND known_at <= ?",
            [*issuer_forms, now],
        ).fetchall()
    }
    issuers.update(cik for (cik,) in conn.execute("SELECT DISTINCT cik FROM securities").fetchall())
    return IncrementalIndexState(
        now,
        rows,
        frozenset(issuers),
        pending,
        filers,
        daily,
        cursors,
        quarterly,
        settled_listed_on,
    )


def _quarter_last_modified(path: Path) -> datetime | None:
    """The `Last-Modified` a cached quarterly file's sidecar validates it with,
    or `None` when the sidecar is absent, unreadable, or it does not bind to
    `path` by size and mtime: #3908, an unknown validator, so the caller
    refetches rather than crash or treat the file as fresh."""
    from email.utils import parsedate_to_datetime

    from tradepartner.adapters import edgar_raw

    try:
        stat = path.stat()
        sidecar = json.loads(edgar_raw._validators_path(path).read_text())
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    if (
        not isinstance(sidecar, dict)
        or sidecar.get("size") != stat.st_size
        or sidecar.get("mtime_ns") != stat.st_mtime_ns
        or not isinstance(sidecar.get("last_modified"), str)
    ):
        return None
    try:
        stamp = parsedate_to_datetime(sidecar["last_modified"])
    except (TypeError, ValueError):
        return None
    if stamp.utcoffset() is None:
        return None
    return stamp.astimezone(UTC)


def _quarter_validator(
    settings: Settings, source: Any, quarter: tuple[int, int], path: Path
) -> tuple[datetime, bool]:
    """`path`'s `Last-Modified` and whether a refetch replaced its body, refetching
    through the same conditional GET the fetch path uses when its cache carries
    no usable sidecar (#3908) and re-reading the body when that fetch changed it
    (no stored sidecar means no stored cursor, so the quarter must be read)."""
    from tradepartner.adapters import edgar_raw

    modified = _quarter_last_modified(path) if path.is_file() else None
    if modified is not None:
        return modified, False
    # No usable sidecar sends no validator, so this requests the whole file
    # again and writes a fresh sidecar beside it.
    path, changed = edgar_raw.cached_quarterly_index(
        quarter[0], quarter[1], settings=settings, client=source._client
    )
    modified = _quarter_last_modified(path)
    if modified is None:
        raise ValueError(f"quarterly index {path.name} is cached without a usable validator")
    return modified, changed


def _daily_cursor(file: Any) -> Any:
    """Convert SEC's Eastern wall time and human-readable size for the cursor table."""
    stamp = datetime.strptime(file.last_modified, "%m/%d/%Y %I:%M:%S %p").replace(
        tzinfo=ZoneInfo("America/New_York")
    )
    size = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(B|KB|MB|GB)", file.size)
    if size is None:
        raise ValueError(f"daily index listing has invalid size for {file.name}")
    multiplier = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}[size[2]]
    return replace(
        file,
        last_modified=stamp.strftime("%Y-%m-%d %H:%M:%S"),
        size=str(int(Decimal(size[1]) * multiplier)),
    )


def _prepare_index(
    settings: Settings,
    source: FilingSource,
    now: datetime,
    *,
    quarter_filter: tuple[int, int] | None = None,
    dry_run: bool = False,
) -> _IndexBatch:
    """Fetch index inputs outside the writer lock and propose rows. With the raw
    archive on, each daily file is kept before it is parsed (plan T347)."""
    provenance = _IndexProvenance.start(settings, dry_run=dry_run)
    keeps = provenance is not None and hasattr(source, "daily_index_keeper")
    previous = getattr(source, "daily_index_keeper", None)
    if keeps:
        cast(Any, source).daily_index_keeper = cast(_IndexProvenance, provenance).keep
    try:
        batch = _propose_index(settings, source, now, quarter_filter=quarter_filter)
    finally:
        if keeps:
            cast(Any, source).daily_index_keeper = previous
    return replace(batch, provenance=provenance)


def _propose_index(
    settings: Settings,
    source: FilingSource,
    now: datetime,
    *,
    quarter_filter: tuple[int, int] | None = None,
) -> _IndexBatch:
    """`_prepare_index`'s work: fetch the inputs and propose rows."""
    from tradepartner.adapters import edgar_raw
    from tradepartner.adapters.daily_index import daily_files_to_read, parse_daily_listing
    from tradepartner.adapters.edgar import parse_filing_index
    from tradepartner.adapters.edgar_source import EdgarFilingSource
    from tradepartner.adapters.index_reconcile import quarterly_listed_on, select_quarters

    with open_read_only(settings, retry=True) as conn:
        snapshot = index_snapshot_id(conn)
        writer_version = _writer_version(conn)
    # A rebuild chunk re-reads its quarter's daily files: a rule change must
    # reach the unsettled quarters too, not only the settled `form.idx` ones.
    reread = (
        None
        if quarter_filter is None
        else f"daily-index/{quarter_filter[0]}/QTR{quarter_filter[1]}/"
    )
    daily: list[Any] = []
    quarterly: dict[tuple[int, int], tuple[str, date]] = {}
    settled_days: dict[tuple[int, int], date] = {}
    quarterly_files: list[tuple[str, datetime, int, str]] = []
    if isinstance(source, EdgarFilingSource):
        quarters = _index_quarters(settings.edgar.index_first_year, now)
        with open_read_only(settings, retry=True) as conn:
            # #2873: a statement backfill's `ok` row reads no index; its finish
            # time is not the last time the quarters were looked at.
            last = conn.execute(
                "SELECT finished_at FROM ingestion_runs WHERE source = 'edgar_index' "
                "AND status = 'ok' AND mode <> ? ORDER BY rowid DESC LIMIT 1",
                [STATEMENT_BACKFILL],
            ).fetchone()
        for year, number in quarters:
            if quarter_filter is not None and (year, number) > quarter_filter:
                continue
            # #3908: one clock decides "settled" for a pass, the source's start
            # (equal to `now` for a nightly), so a quarter that settles while a
            # rebuild runs takes no cache-only path here that the walk and the
            # adapter would instead read with daily files (or none).
            if source._settled_before_restart((year, number)):
                # #2864: a quarter that settled since the last ok index run (a
                # key-off gap) still owes its daily files, which a nightly
                # run would have read before the quarter settled.
                if (
                    quarter_filter is None
                    and last is not None
                    and not source._settled((year, number), last[0])
                ):
                    listing = edgar_raw.daily_index_listing(
                        year, number, settings=settings, client=source._client
                    )
                    daily.extend(
                        _daily_cursor(file) for file in parse_daily_listing(listing, year, number)
                    )
                if quarter_filter is not None and (year, number) != quarter_filter:
                    continue  # the new-issuer walk uses this quarter's cached copy
                path, changed = edgar_raw.cached_quarterly_index(
                    year, number, settings=settings, client=source._client
                )
                modified = _quarter_last_modified(path)
                if modified is None:
                    raise ValueError(
                        f"quarterly index {path.name} is cached without a usable validator"
                    )
                listed = quarterly_listed_on(modified)
                settled_days[(year, number)] = listed
                if changed or quarter_filter is not None:
                    body = gzip.decompress(path.read_bytes())
                    quarterly[(year, number)] = body.decode("utf-8"), listed
                    quarterly_files.append(
                        (
                            f"full-index/{year}/QTR{number}/form.idx",
                            modified,
                            len(body),
                            hashlib.sha256(body).hexdigest(),
                        )
                    )
            else:
                listing = edgar_raw.daily_index_listing(
                    year, number, settings=settings, client=source._client
                )
                daily.extend(
                    _daily_cursor(file) for file in parse_daily_listing(listing, year, number)
                )
        if quarter_filter is None:
            chosen = select_quarters(
                now=now,
                last_ok_run_at=None if last is None else last[0],
                changed={Quarter(*q) for q in quarterly},
                settle_days=settings.edgar.index_settle_days,
                first_year=settings.edgar.index_first_year,
                recent_quarters=settings.edgar.reconcile_recent_quarters,
            )
            for selected in chosen.quarters:
                q = selected.year, selected.number
                if q in quarterly:
                    continue
                path = Path(settings.edgar.cache_dir) / "index" / f"{q[0]}-QTR{q[1]}.idx.gz"
                modified, _changed = _quarter_validator(settings, source, q, path)
                body = gzip.decompress(path.read_bytes())
                listed = quarterly_listed_on(modified)
                quarterly[q] = body.decode("utf-8"), listed
                quarterly_files.append(
                    (
                        f"full-index/{q[0]}/QTR{q[1]}/form.idx",
                        modified,
                        len(body),
                        hashlib.sha256(body).hexdigest(),
                    )
                )
        # A new issuer's walk may read an older settled cache without a GET.
        # Supply its listing date even when this run did not reconcile it. A
        # quarter still open when the source started is never one a chunk
        # refetches, so a rebuild's later clock cannot put it out of `now`'s range.
        for year, number in _index_quarters(settings.edgar.index_first_year, now):
            quarter = (year, number)
            if quarter in settled_days or not source._settled_before_restart(quarter):
                continue
            path = Path(settings.edgar.cache_dir) / "index" / f"{year}-QTR{number}.idx.gz"
            if path.is_file():
                modified, changed = _quarter_validator(settings, source, quarter, path)
                settled_days[quarter] = quarterly_listed_on(modified)
                if changed and quarter not in quarterly:
                    # A body the refetch replaced was never reconciled: read it
                    # now rather than let a stored-looking cursor skip it.
                    body = gzip.decompress(path.read_bytes())
                    quarterly[quarter] = body.decode("utf-8"), settled_days[quarter]
                    quarterly_files.append(
                        (
                            f"full-index/{year}/QTR{number}/form.idx",
                            modified,
                            len(body),
                            hashlib.sha256(body).hexdigest(),
                        )
                    )
    candidate_accessions: frozenset[str] | None = None
    candidate_ciks: frozenset[str] = frozenset()
    if isinstance(source, EdgarFilingSource):
        with open_read_only(settings, retry=True) as conn:
            old_cursors = {
                path: (
                    modified.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S"),
                    str(size),
                )
                for path, modified, size in conn.execute(
                    "SELECT path, last_modified, size FROM edgar_index_files "
                    "WHERE path LIKE 'daily-index/%'"
                ).fetchall()
                if reread is None or not path.startswith(reread)
            }
            known_issuers = {
                cik for (cik,) in conn.execute("SELECT DISTINCT cik FROM securities").fetchall()
            }
            listed_forms = sorted(set(settings.master.issuer_forms) - {"25", "25-NSE"})
            marks = ", ".join("?" for _ in listed_forms)
            known_issuers.update(
                cik
                for (cik,) in conn.execute(
                    f"SELECT DISTINCT cik FROM filing_index WHERE form IN ({marks}) "
                    "AND known_at <= ?",
                    [*listed_forms, now],
                ).fetchall()
            )
        candidates: set[str] = set()
        possible_new: set[str] = set()
        issuer_forms = set(settings.master.issuer_forms) | {"25", "25-NSE"}
        for file in daily_files_to_read(tuple(daily), old_cursors):
            for row in source._incremental_daily_rows(file):
                candidates.add(row.accession)
                if row.form in issuer_forms and row.cik not in known_issuers:
                    possible_new.add(row.cik)
        for text, _listed in quarterly.values():
            for row in parse_filing_index(text, {}).unstamped:
                candidates.add(row.accession)
                if row.form in issuer_forms and row.cik not in known_issuers:
                    possible_new.add(row.cik)
        with open_read_only(settings, retry=True) as conn:
            for year, number in quarterly:
                first_day = date(year, number * 3 - 2, 1)
                last_day = date(year + 1, 1, 1) if number == 4 else date(year, number * 3 + 1, 1)
                candidates.update(
                    accession
                    for (accession,) in conn.execute(
                        "SELECT DISTINCT accession FROM filing_index "
                        "WHERE filed_on >= ? AND filed_on < ?",
                        [first_day, last_day],
                    ).fetchall()
                )
        candidate_accessions = frozenset(candidates)
        candidate_ciks = frozenset(possible_new)
    with open_read_only(settings, retry=True) as conn:
        state = _index_state(
            conn,
            settings,
            now,
            tuple(daily),
            quarterly,
            settled_days,
            candidate_accessions=candidate_accessions,
            candidate_ciks=candidate_ciks,
            reread_prefix=reread,
        )
    proposal = source.incremental_index(state)
    read_files = list(quarterly_files)
    daily_read = list(proposal.files_read)
    if isinstance(source, EdgarFilingSource):
        issuer_forms = set(settings.master.issuer_forms) | {"25", "25-NSE"}
        new_issuers = {
            row.cik
            for row in proposal.rows
            if row.cik not in state.issuer_ciks and row.form in issuer_forms
        }
        # #2921: each file's quarter parsed once and membership a set lookup,
        # not a list scan per new issuer and file.
        file_quarters = []
        for file in state.daily_files:
            day = date.fromisoformat(file.name.split(".")[1])
            file_quarters.append((file, (day.year, (day.month - 1) // 3 + 1)))
        already_read = set(daily_read)
        for cik in new_issuers:
            first, last = proposal.filers[cik]
            for file, quarter in file_quarters:
                if first <= quarter <= last and file not in already_read:
                    daily_read.append(file)
                    already_read.add(file)
            for year, number in _index_quarters(settings.edgar.index_first_year, now):
                quarter = (year, number)
                if not first <= quarter <= last or quarter not in settled_days:
                    continue
                path = Path(settings.edgar.cache_dir) / "index" / f"{year}-QTR{number}.idx.gz"
                # This walk runs after the proposal, and every quarter in
                # `settled_days` was validated above in this run, so a missing
                # sidecar here cannot happen; fail closed, never refetch (a
                # refetch now would date the quarter without proposing its rows).
                modified = _quarter_last_modified(path)
                if modified is None:
                    raise ValueError(
                        f"quarterly index {path.name} is cached without a usable validator"
                    )
                body = gzip.decompress(path.read_bytes())
                read_files.append(
                    (
                        f"full-index/{year}/QTR{number}/form.idx",
                        modified,
                        len(body),
                        hashlib.sha256(body).hexdigest(),
                    )
                )
    for file in daily_read:
        day = date.fromisoformat(file.name.split(".")[1])
        path = edgar_raw.daily_index_file_path(
            day.year, (day.month - 1) // 3 + 1, file.name, settings=settings
        )
        body = path.read_bytes()
        modified = (
            datetime.fromisoformat(file.last_modified)
            .replace(tzinfo=ZoneInfo("America/New_York"))
            .astimezone(UTC)
        )
        read_files.append((file.path, modified, int(file.size), hashlib.sha256(body).hexdigest()))
    return _IndexBatch(
        snapshot,
        writer_version,
        proposal,
        tuple({item[0]: item for item in read_files}.values()),
        state.issuer_ciks,
    )


def _write_index_tables(
    conn: duckdb.DuckDBPyConnection,
    proposal: Any,
    files: Sequence[tuple[str, datetime, int, str]],
    run_id: str,
) -> None:
    """Write the pending rows, filers and file cursors with a fixed number of
    set-based statements (#3959). `edgar_filers` holds every CIK ever seen, so a
    row-at-a-time upsert of all of them cost more every quarter; only the new or
    changed filers are written now. The stored rows are those the row loop wrote."""
    import pyarrow as pa

    desired = {(row.cik, row.accession): row for row in proposal.pending}
    pending_schema = pa.schema(
        [
            ("cik", pa.string()),
            ("accession", pa.string()),
            ("form", pa.string()),
            ("company_name", pa.string()),
            ("filed_on", pa.date32()),
            ("listed_on", pa.date32()),
            ("list_position", pa.int32()),
        ]
    )
    pending = pa.Table.from_pylist(
        [
            {
                "cik": row.cik,
                "accession": row.accession,
                "form": row.form,
                "company_name": row.company_name,
                "filed_on": row.filed_on,
                "listed_on": row.listed_on,
                "list_position": row.list_position,
            }
            for row in desired.values()
        ],
        schema=pending_schema,
    )
    filers = pa.table(
        {
            "cik": pa.array(list(proposal.filers), type=pa.string()),
            "first_quarter": pa.array(
                [f"{first[0]}Q{first[1]}" for first, _ in proposal.filers.values()],
                type=pa.string(),
            ),
            "last_quarter": pa.array(
                [f"{last[0]}Q{last[1]}" for _, last in proposal.filers.values()],
                type=pa.string(),
            ),
        }
    )
    latest_files = {item[0]: item for item in files}.values()
    cursor_files = pa.Table.from_pylist(
        [
            {"path": path, "last_modified": modified, "size": size, "sha256": digest}
            for path, modified, size, digest in latest_files
        ],
        schema=pa.schema(
            [
                ("path", pa.string()),
                ("last_modified", pa.timestamp("us", tz="UTC")),
                ("size", pa.int64()),
                ("sha256", pa.string()),
            ]
        ),
    )
    names = ("_t3959_pending", "_t3959_filers", "_t3959_files")
    for name, table in zip(names, (pending, filers, cursor_files), strict=True):
        conn.register(name, table)
    try:
        conn.execute(
            "DELETE FROM filing_index_pending p WHERE NOT EXISTS ("
            "SELECT 1 FROM _t3959_pending t WHERE t.cik = p.cik AND t.accession = p.accession)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO filing_index_pending "
            "(cik, accession, form, company_name, filed_on, listed_on, list_position) "
            "SELECT cik, accession, form, company_name, filed_on, listed_on, list_position "
            "FROM _t3959_pending"
        )
        conn.execute(
            "INSERT OR REPLACE INTO edgar_filers (cik, first_quarter, last_quarter) "
            "SELECT t.cik, t.first_quarter, t.last_quarter FROM _t3959_filers t "
            "LEFT JOIN edgar_filers e ON e.cik = t.cik "
            "WHERE e.cik IS NULL OR e.first_quarter IS DISTINCT FROM t.first_quarter "
            "OR e.last_quarter IS DISTINCT FROM t.last_quarter"
        )
        conn.execute(
            "INSERT OR REPLACE INTO edgar_index_files "
            "(path, last_modified, size, sha256, run_id) "
            "SELECT path, last_modified, size, sha256, ? FROM _t3959_files",
            [run_id],
        )
    finally:
        for name in names:
            conn.unregister(name)


def _write_index_state(
    conn: duckdb.DuckDBPyConnection,
    batch: _IndexBatch,
    now: datetime,
    run_id: str,
    *,
    mode: str = MODE,
) -> tuple[int, str]:
    """Commit T319's proposal and every file cursor with the caller's chunk. With
    a recorder (plan T347), its manifest is written last, under `run_id` and
    `mode`, before the caller writes the run row that cites it."""
    if index_snapshot_id(conn) != batch.snapshot or _writer_version(conn) != batch.writer_version:
        raise _IndexConflict("EDGAR index changed since the fetch snapshot; retry the run")
    proposal = batch.proposal
    if batch.provenance is not None:
        batch.provenance.mark(conn, proposal.listings)
    counts = _insert_index_listings(conn, proposal.listings, now)
    _write_index_tables(conn, proposal, batch.files, run_id)
    numbers = dict(proposal.counts)
    numbers.update(
        index_added=counts.added,
        index_revised=counts.revised,
        index_refused=numbers.get("index_refused", 0) + counts.changed,
        index_stale_listing=numbers.get("index_stale_listing", 0) + counts.stale,
    )
    if batch.provenance is not None:
        batch.provenance.finish(conn, proposal.listings, batch.files, run_id=run_id, mode=mode)
        numbers["index_unattributed"] = batch.provenance.unattributed
    message = "; ".join(f"{key}: {value}" for key, value in sorted(numbers.items()))
    return counts.added + counts.revised, message


def _insert_index_listings(
    conn: duckdb.DuckDBPyConnection,
    listings: Sequence[stored_index.Listing],
    now: datetime,
) -> stored_index.InsertCounts:
    """Bulk insert an all-new quarter; delegate every mixed/revision case to T318."""
    import pyarrow as pa

    keys = {(row.cik, row.accession) for row in listings}
    if not listings or len(keys) != len(listings):
        return stored_index.insert_listings(conn, list(listings), now)
    if any(row.accepted_at > now or row.listed_on > now.date() for row in listings):
        return stored_index.insert_listings(conn, list(listings), now)
    table = pa.Table.from_pylist(
        [
            {
                "cik": row.cik,
                "accession": row.accession,
                "form": row.form,
                "company_name": row.company_name,
                "filed_on": row.filed_on,
                "accepted_at": row.accepted_at,
                "listed_on": row.listed_on,
                "list_position": row.list_position,
            }
            for row in listings
        ]
    )
    conn.register("_t323_index_batch", table)
    try:
        existing = conn.execute(
            "SELECT count(*) FROM _t323_index_batch b JOIN filing_index f "
            "ON b.cik = f.cik AND b.accession = f.accession"
        ).fetchone()
        if existing is None or existing[0]:
            return stored_index.insert_listings(conn, list(listings), now)
        conn.execute(
            "INSERT INTO filing_index "
            "(cik, accession, form, company_name, filed_on, accepted_at, listed_on, "
            "list_position, known_at, ingested_at, source, provenance) "
            "SELECT cik, accession, form, company_name, filed_on, accepted_at, listed_on, "
            "list_position, accepted_at, ?, 'edgar', 'filing' FROM _t323_index_batch",
            [now],
        )
        return stored_index.InsertCounts(added=len(listings))
    finally:
        conn.unregister("_t323_index_batch")


def _index_head(settings: Settings, provenance: _IndexProvenance | None) -> str:
    """The rule fingerprint and, with a written manifest, `; provenance_sha256=<hex>`
    (plan T347): the part of an index run message no cut may reach."""
    from tradepartner.store.build_fingerprint import build_fingerprint

    head = f"rule_fingerprint: {build_fingerprint(settings).hash}"
    if provenance is not None and provenance.digest is not None:
        head += f"; {PROVENANCE_KEY}={provenance.digest}"
    if len(head) > settings.ingest.max_message_chars:
        raise ValueError("EDGAR index run metadata exceeds ingest.max_message_chars")
    return head


def _index_run_message(
    settings: Settings, counts: str, files: int, provenance: _IndexProvenance | None = None
) -> str:
    """Stable metadata at the front of the EDGAR index run row; the counts after
    it may be cut at `ingest.max_message_chars`."""
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_bytes = rss if sys.platform == "darwin" else rss * 1024
    message = (
        f"{_index_head(settings, provenance)}; "
        f"files_read: {files}; peak_rss_bytes: {rss_bytes}; {counts}"
    )
    return _clean(message, settings)


def _index_run_cursor(
    settings: Settings,
    cursor: str,
    snapshot_values: Mapping[str, frozenset[tuple[str, str]]] | None = None,
    touch_cursor: Mapping[str, Any] | None = None,
) -> str:
    """Keep the unabridged per-name values on the run row, outside the message cap."""
    from tradepartner.store.build_fingerprint import build_fingerprint

    return json.dumps(
        {
            "cursor": cursor,
            "per_name": build_fingerprint(settings).per_name,
            "snapshot": {cik: sorted(values) for cik, values in (snapshot_values or {}).items()},
            "touch": dict(touch_cursor or {}),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _per_name_entries(values: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Shape config values for T320's per-entry diff, retaining each named CIK."""
    from tradepartner.store.touched import PerNameEntry

    out: dict[str, dict[str, PerNameEntry]] = {}
    for name, value in values.items():
        entries: dict[str, PerNameEntry] = {}
        items = value.items() if isinstance(value, dict) else enumerate(value)
        for key, item in items:
            raw = json.dumps(item, sort_keys=True, default=str)
            label = str(key) if isinstance(value, dict) else str(item)
            ciks = frozenset(re.findall(r"(?<!\d)\d{10}(?!\d)", f"{label} {raw}"))
            entries[label] = PerNameEntry(raw, ciks)
        out[name] = entries
    return out


def _snapshot_values(
    entries: Sequence[CompanySnapshotEntry],
) -> dict[str, frozenset[tuple[str, str]]]:
    grouped: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for entry in entries:
        grouped[entry.cik].add((entry.ticker, entry.exchange))
    return {cik: frozenset(values) for cik, values in grouped.items()}


def _cache_completeness(
    source: FilingSource, issuer_ciks: frozenset[str]
) -> tuple[dict[str, bool], dict[str, bool]]:
    """Check the same per-CIK cache keys T323a uses before choosing touched CIKs."""
    from tradepartner.adapters import edgar_source

    if not isinstance(source, edgar_source.EdgarFilingSource):
        return {}, {}
    facts: dict[str, bool] = {}
    statements: dict[str, bool] = {}
    forms = set(source._settings.edgar.cover_page_forms)
    for cik in issuer_ciks:
        latest = source._facts_cache_key(source._load_stamps(cik), forms)
        if latest is None:
            continue
        path = source._cache / "facts" / f"v{edgar_source.PARSER_VERSION}" / f"{cik}.json"
        facts[cik] = edgar_source._cached_latest(path, cik) == latest
        if source._settings.edgar.statement_facts_enabled:
            statements[cik] = edgar_source._cached_key(
                source._statement_cache_path(cik), cik, edgar_source.STATEMENT_VERSION
            ) == source._statement_key(latest)
    return facts, statements


def _stored_ciks_of(
    conn: duckdb.DuckDBPyConnection, accessions: Collection[str]
) -> dict[str, set[str]]:
    """Every CIK any stored revision lists under each of ``accessions``, read in
    one scan (#2921), not one per accession. Each accession is a key, with an
    empty set when no row has it."""
    found: dict[str, set[str]] = {accession: set() for accession in accessions}
    if found:
        for accession, cik in conn.execute(
            "SELECT DISTINCT accession, cik FROM filing_index "
            "WHERE accession IN (SELECT unnest(?::VARCHAR[]))",
            [sorted(found)],
        ).fetchall():
            found[accession].add(cik)
    return found


def _index_touch_state(
    settings: Settings,
    source: FilingSource,
    now: datetime,
    previous_at: datetime | None,
    previous: Mapping[str, Any],
    proposal: Any,
) -> dict[str, Any]:
    """Read T320's cache and clock boundaries before limiting the build."""
    from tradepartner.adapters import edgar_raw, edgar_source

    if not isinstance(source, edgar_source.EdgarFilingSource):
        return {}
    failures = {
        accession: [
            accession[:10],
            entry.get("kind") not in ("collision", "transient")
            and int(entry.get("count", 0)) >= settings.edgar.max_filing_failures,
            bool(entry.get("accepted", False)),
        ]
        for accession, entry in source._failure_store().items()
    }
    cached_periods = set(source._cached_fsn_periods())
    listed_periods = set(edgar_raw.fsn_periods(settings=settings, client=source._client))
    periods = sorted(cached_periods | listed_periods)
    prior_periods = set(previous.get("fsn_periods", periods))
    new_periods = set(periods) - prior_periods
    new_accessions: set[str] = set()
    for period in new_periods:
        manifest = source._load_fsn_manifest(period)
        if manifest is not None:
            new_accessions.update(manifest.get("accessions_extracted", ()))
    old_lag = previous.get("lag_start")
    starts = [edgar_source._fsn_period_start(period) for period in periods]
    lag_start = max(starts).isoformat() if starts else None
    accession_ciks: dict[str, set[str]] = defaultdict(set)
    for row in proposal.listings:
        accession_ciks[row.accession].add(row.cik)
    relevant = set(failures) | set(previous.get("failures", {})) | new_accessions
    with open_read_only(settings, retry=True) as conn:
        for accession, ciks in _stored_ciks_of(conn, relevant).items():
            accession_ciks[accession].update(ciks)
        settled: set[str] = set()
        if previous_at is not None:
            for year, number in _index_quarters(settings.edgar.index_first_year, now):
                quarter = (year, number)
                if source._settled(quarter, now) and not source._settled(quarter, previous_at):
                    first = date(year, 3 * number - 2, 1)
                    end = date(year + 1, 1, 1) if number == 4 else date(year, 3 * number + 1, 1)
                    settled.update(
                        cik
                        for (cik,) in conn.execute(
                            "SELECT DISTINCT cik FROM filing_index "
                            "WHERE filed_on >= ? AND filed_on < ?",
                            [first, end],
                        ).fetchall()
                    )
        lag_ciks: set[str] = set()
        if old_lag and lag_start and old_lag != lag_start:
            lag_ciks.update(
                cik
                for (cik,) in conn.execute(
                    "SELECT DISTINCT cik FROM filing_index WHERE accepted_at >= ? "
                    "AND accepted_at < ?",
                    [min(old_lag, lag_start), max(old_lag, lag_start)],
                ).fetchall()
            )
        newly_known: set[str] = set()
        if previous_at is not None:
            newly_known.update(
                cik
                for (cik,) in conn.execute(
                    "SELECT DISTINCT cik FROM filing_index WHERE accepted_at > ? "
                    "AND accepted_at <= ?",
                    [previous_at, now],
                ).fetchall()
            )
            # A name change (#3057) that became known since the last run: its
            # CIK's new-ticker listing row is derived from it, so rebuild it.
            newly_known.update(
                security_cik(security_id)
                for (security_id,) in conn.execute(
                    "SELECT DISTINCT security_id FROM symbol_changes "
                    "WHERE known_at > ? AND known_at <= ?",
                    [previous_at, now],
                ).fetchall()
            )
        if new_periods and starts:
            first_new = min(edgar_source._fsn_period_start(period) for period in new_periods)
            settled.update(
                cik
                for (cik,) in conn.execute(
                    "SELECT DISTINCT cik FROM filing_index WHERE accepted_at >= ?",
                    [first_new],
                ).fetchall()
            )
    unread = {
        cik
        for cik, count in source._unread_runs().items()
        if count >= settings.edgar.stamp_sgml_fallback_runs
    }
    return {
        "failures": failures,
        "fsn_periods": periods,
        "lag_start": lag_start,
        "filename_incomplete": sorted(source.filename_incomplete_ciks),
        "new_fsn_accessions": sorted(new_accessions),
        "accession_ciks": {key: sorted(value) for key, value in accession_ciks.items()},
        "settled_ciks": sorted(settled),
        "lag_window_start_ciks": sorted(lag_ciks),
        "unread_run_reached_ciks": sorted(unread),
        "newly_known_ciks": sorted(newly_known),
    }


def _pending_snapshot_ciks(
    settings: Settings,
    now: datetime,
    current: Mapping[str, frozenset[tuple[str, str]]],
) -> frozenset[str]:
    """Keep a first ticker sighting in the build until its second fetch confirms it."""
    with open_read_only(settings, retry=True) as conn:
        rows = conn.execute(
            "WITH latest AS (SELECT cik, ticker, exchange, "
            "row_number() OVER (PARTITION BY cik ORDER BY known_at DESC) AS rn "
            "FROM snapshot_sightings WHERE known_at <= ?) "
            "SELECT s.cik, s.ticker, s.exchange FROM latest s WHERE s.rn = 1 "
            "AND NOT EXISTS (SELECT 1 FROM listings l JOIN securities sec "
            "ON l.security_id = sec.security_id WHERE sec.cik = s.cik "
            "AND l.ticker = s.ticker AND l.exchange = s.exchange AND l.known_at <= ?)",
            [now, now],
        ).fetchall()
    return frozenset(
        cik for cik, ticker, exchange in rows if (ticker, exchange) in current.get(cik, ())
    )


def _touched_for_index(
    settings: Settings,
    proposal: Any,
    previous: Mapping[str, Any],
    issuer_ciks: frozenset[str],
    now: datetime,
    *,
    source: FilingSource,
    previous_snapshot: Mapping[str, frozenset[tuple[str, str]]],
    current_snapshot: Mapping[str, frozenset[tuple[str, str]]],
    previous_touch: Mapping[str, Any] | None = None,
    current_touch: Mapping[str, Any] | None = None,
) -> tuple[frozenset[str], frozenset[str]]:
    """T320's explicit row and config triggers, then T321's rotation share."""
    from tradepartner.store.build_fingerprint import build_fingerprint
    from tradepartner.store.drift_check import rotation_share, session_night
    from tradepartner.store.touched import FailureState, TouchedInputs, touched_ciks

    per_name = build_fingerprint(settings).per_name
    fact_complete, statement_complete = _cache_completeness(source, issuer_ciks)
    chains = set()
    for entry in settings.master.chains:
        chains.update(re.findall(r"(?<!\d)\d{10}(?!\d)", entry))
    before = previous_touch or {}
    after = current_touch or {}

    def failures(values: Mapping[str, Any]) -> dict[str, FailureState]:
        return {
            accession: FailureState(str(value[0]), bool(value[1]), bool(value[2]))
            for accession, value in values.get("failures", {}).items()
        }

    inputs = TouchedInputs(
        inserted_ciks=frozenset(row.cik for row in proposal.rows),
        companyfacts_complete=fact_complete,
        statement_complete=statement_complete,
        previous_failures=failures(before),
        current_failures=failures(after),
        filename_incomplete_ciks=frozenset(before.get("filename_incomplete", ())),
        new_fsn_accessions=frozenset(after.get("new_fsn_accessions", ())),
        accession_ciks={
            accession: frozenset(ciks)
            for accession, ciks in after.get("accession_ciks", {}).items()
        },
        previous_snapshot=previous_snapshot,
        current_snapshot=current_snapshot,
        previous_per_name_lists=_per_name_entries(previous),
        current_per_name_lists=_per_name_entries(per_name),
        master_chains_ciks=frozenset(chains),
        settled_ciks=frozenset(after.get("settled_ciks", ())),
        lag_window_start_ciks=frozenset(after.get("lag_window_start_ciks", ())),
        unread_run_reached_ciks=frozenset(after.get("unread_run_reached_ciks", ())),
        newly_known_ciks=frozenset(after.get("newly_known_ciks", ())),
        stamp_changed_ciks=proposal.stamp_changed_ciks,
    )
    touched = frozenset(touched_ciks(inputs))
    rotation = frozenset(
        rotation_share(
            issuer_ciks - touched,
            session_night(now.date()),
            settings.edgar.verify_rotation_days,
            "edgar_index",
        )
    )
    return touched, rotation


def _prepare_indexed_filings(
    settings: Settings,
    recorded: _Recorded,
    clock: Callable[[], datetime],
    *,
    dry_run: bool,
) -> _IndexBatch:
    """Gate, fetch T319's index, then fetch the build from table plus proposals."""
    _index_gate(settings)
    source = _unwrap(recorded)
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    batch = _prepare_index(settings, source, now, dry_run=dry_run)
    with open_read_only(settings, retry=True) as conn:
        old = _last_ok_index_row(conn)
    previous: Mapping[str, Any] = {}
    previous_touch: Mapping[str, Any] = {}
    previous_at: datetime | None = None
    previous_snapshot: Mapping[str, frozenset[tuple[str, str]]] = {}
    if old is not None:
        try:
            prior = json.loads(old[0])
            previous = prior.get("per_name", {})
            previous_touch = prior.get("touch", {})
            previous_at = old[1]
            previous_snapshot = {
                cik: frozenset(tuple(pair) for pair in pairs)
                for cik, pairs in prior.get("snapshot", {}).items()
            }
        except (TypeError, ValueError, AttributeError):
            previous = {}
    touch_state = _index_touch_state(
        settings, source, now, previous_at, previous_touch, batch.proposal
    )
    current_snapshot = _snapshot_values(list(recorded._ask("companies_snapshot")))
    touched, rotation = _touched_for_index(
        settings,
        batch.proposal,
        previous,
        batch.issuer_ciks,
        now,
        source=source,
        previous_snapshot=previous_snapshot,
        current_snapshot=current_snapshot,
        previous_touch=previous_touch,
        current_touch=touch_state,
    )
    pending_snapshot = _pending_snapshot_ciks(settings, now, current_snapshot)
    if pending_snapshot:
        touched = touched | pending_snapshot
        rotation = rotation - pending_snapshot
    batch = replace(
        batch,
        touched=touched,
        rotation=rotation,
        snapshot_values=current_snapshot,
        touch_cursor={
            key: touch_state[key]
            for key in ("failures", "fsn_periods", "lag_start", "filename_incomplete")
            if key in touch_state
        },
    )
    recorded.limited_ciks = touched
    recorded.benchmark_tickers = frozenset(settings.benchmarks)
    rotated = _Recorded(source) if rotation else None
    if rotated is not None:
        rotated.limited_ciks = rotation
        rotated.benchmark_tickers = frozenset(settings.benchmarks)
    bind = getattr(source, "use_index", None)
    if callable(bind):
        with open_read_only(settings, retry=True) as conn:
            if (
                index_snapshot_id(conn) != batch.snapshot
                or _writer_version(conn) != batch.writer_version
            ):
                raise _IndexConflict("EDGAR index changed since the fetch snapshot; retry the run")
        bind(
            cast(duckdb.DuckDBPyConnection, _IndexReadProxy(settings)),
            batch.proposal.listings,
            touched_ciks=touched | rotation,
        )
        _prefetch(recorded, settings, dry_run=dry_run)
        if rotated is not None:
            _fetch_and_gate(rotated, settings)
            rotated.frozen = True
    else:
        _prefetch(recorded, settings, dry_run=dry_run)
        if rotated is not None:
            _fetch_and_gate(rotated, settings)
            rotated.frozen = True
    return replace(batch, rotation_recorded=rotated)


def _last_ok_index_row(conn: duckdb.DuckDBPyConnection) -> tuple[Any, Any] | None:
    """The last `ok` `edgar_index` row's cursor, and the window start T320
    diffs from: the finish of the last `ok` row that read the index. A
    statement backfill's `ok` row (#2826) reads none, so it never moves the
    start past quarters and acceptances no nightly has seen."""
    return conn.execute(
        "SELECT chunk_cursor, (SELECT finished_at FROM ingestion_runs "
        "WHERE source = 'edgar_index' AND status = 'ok' AND mode <> ? "
        "ORDER BY rowid DESC LIMIT 1) FROM ingestion_runs "
        "WHERE source = 'edgar_index' AND status = 'ok' ORDER BY rowid DESC LIMIT 1",
        [STATEMENT_BACKFILL],
    ).fetchone()


def _rotation_report(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    batch: _IndexBatch,
    now: datetime,
) -> str:
    """Rebuild a rotating untouched share read-only and compare current rows."""
    from tradepartner.store.drift_check import compare_rows, drift_message

    if not batch.rotation or batch.rotation_recorded is None:
        return "incremental_drift: 0"
    # #3822: a rotation CIK whose own fetch failed was rebuilt from missing
    # inputs; comparing it would report an outage as drift.
    skipped = set(getattr(_unwrap(batch.rotation_recorded), "item_failed_ciks", ()))
    rotation = batch.rotation - skipped
    if not rotation:
        return "incremental_drift: 0"
    earlier = tuple(
        entry
        for entry in stored_snapshot_history(conn, now)
        if entry.cik in rotation or entry.ticker in settings.benchmarks
    )
    master, delistings, classes, facts, _unmatched = _build_filings(
        batch.rotation_recorded,
        settings,
        now,
        earlier_fetches=earlier,
        renames=stored_rename_changes(conn, now, rotation),
    )
    products: dict[str, Sequence[Row]] = {
        "securities": master.securities,
        "listings": master.listings,
        "delistings": delistings.delistings,
        "classifications": classes.classifications,
        "facts": facts,
    }
    rebuilt: dict[str, dict[str, list[Row]]] = {}
    stored: dict[str, dict[str, list[Row]]] = {}
    for table, rows in products.items():
        for row in rows:
            cik = security_cik(row["security_id"])
            if cik in rotation:
                rebuilt.setdefault(cik, {}).setdefault(table, []).append(row)
        ciks = sorted(rotation)
        for start in range(0, len(ciks), 500):
            chunk = ciks[start : start + 500]
            marks = ", ".join("?" for _ in chunk)
            cursor = conn.execute(
                f"SELECT * FROM {table} WHERE substr(security_id, 1, 10) IN ({marks}) "
                "AND known_at <= ?",
                [*chunk, now],
            )
            columns = [item[0] for item in cursor.description]
            for values in cursor.fetchall():
                row = dict(zip(columns, values, strict=True))
                cik = security_cik(row["security_id"])
                stored.setdefault(cik, {}).setdefault(table, []).append(row)
    keys = {name: fields[0] for name, fields in _TABLES.items() if name in products}
    return drift_message(compare_rows(stored, rebuilt, keys=keys))


def _write_indexed_filings(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    recorded: _Recorded,
    batch: _IndexBatch,
    clock: Callable[[], datetime],
    run_id: str,
    *,
    rebuild_statement_facts: bool,
    rebuild_filing_events: bool,
    rebuild_classifications: bool,
    restamp: Sequence[ManifestRow] | None,
    on_restamp: Callable[[RestampResult], None] | None,
    restamp_window_ok: WindowEarlierOk | None,
) -> tuple[int, str]:
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    _index_gate_conn(conn, settings)
    index_run_id = uuid.uuid4().hex
    index_rows, index_counts = _write_index_state(conn, batch, now, index_run_id)
    source = _unwrap(recorded)
    bind = getattr(source, "use_index", None)
    if callable(bind):
        bind(conn, batch.proposal.listings, touched_ciks=batch.touched | batch.rotation)
    derived_rows, message = _ingest_filings(
        conn,
        settings,
        recorded,
        clock,
        run_id,
        rebuild_statement_facts=rebuild_statement_facts,
        rebuild_filing_events=rebuild_filing_events,
        rebuild_classifications=rebuild_classifications,
        restamp=restamp,
        on_restamp=on_restamp,
        restamp_window_ok=restamp_window_ok,
        touched_ciks=batch.touched,
    )
    rotation_message = _rotation_report(conn, settings, batch, now)
    touch_cursor = _touch_after_build(
        settings, source, batch.touch_cursor, recorded.filename_incomplete_ciks
    )
    index_counts = (
        f"{index_counts}; index_stamp_changed: "
        f"{len(batch.proposal.stamp_changed_ciks)}; {rotation_message}"
    )
    index_run = SourceRun(
        "edgar_index",
        OK,
        index_rows,
        _index_run_cursor(
            settings,
            expected_session(now, settings).isoformat(),
            batch.snapshot_values,
            touch_cursor,
        ),
        _index_run_message(settings, index_counts, len(batch.files), batch.provenance),
    )
    _write_run(conn, index_run_id, now, clock(), index_run, MODE)
    return index_rows + derived_rows, f"{message}; {index_counts}"


def _touch_after_build(
    settings: Settings,
    source: object,
    touch_cursor: Mapping[str, Any],
    recorded_incomplete: Collection[str],
) -> dict[str, Any]:
    """The run row's T320 cursor, with the filename and failure state the build left."""
    out = dict(touch_cursor)
    incomplete = set(recorded_incomplete)
    incomplete.update(getattr(source, "filename_incomplete_ciks", ()))
    incomplete.update(getattr(source, "item_failed_ciks", ()))  # #3822: asked again next run
    out["filename_incomplete"] = sorted(incomplete)
    failure_store = getattr(source, "_failure_store", None)
    if callable(failure_store):
        out["failures"] = {
            accession: [
                accession[:10],
                entry.get("kind") not in ("collision", "transient")
                and int(entry.get("count", 0)) >= settings.edgar.max_filing_failures,
                bool(entry.get("accepted", False)),
            ]
            for accession, entry in failure_store().items()
        }
    return out


def _seed_floor_stop(settings: Settings, cursor: str, where: str) -> IngestResult | None:
    """A FAILED result when the disk is under the ingest floor (or unreadable) at
    a seed step, else `None` (#2857). Writes no row, so a rerun resumes."""
    try:
        refusal = ingest_floor_refusal(settings, lead="seed stopped")
    except OSError as exc:
        refusal = f"seed stopped: could not read free disk ({type(exc).__name__})"
    if refusal is None:
        return None
    return IngestResult((SourceRun("edgar_index", FAILED, 0, cursor, f"{refusal} ({where})"),))


def _rebuild_index_session(
    settings: Settings,
    filings: FilingSource,
    *,
    clock: Callable[[], datetime],
    dry_run: bool,
    prices: PriceSource,
    fenced_out: set[str] | None = None,
    progress: Progress | None = None,
) -> IngestResult:
    """Seed or repair the index in quarter chunks, then publish one ok gate row.
    The CIKs the final chunk fenced are added to `fenced_out` when it is given."""
    from tradepartner.store.build_fingerprint import build_fingerprint

    del prices  # the CLI permits rebuild only with --source edgar
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    fingerprint = build_fingerprint(settings).hash
    quarters = _index_quarters(settings.edgar.index_first_year, now)
    last_partial: str | None = None
    if not dry_run and Path(settings.store.path).exists():
        with open_read_only(settings, retry=True) as conn:
            row = conn.execute(
                "SELECT chunk_cursor, rowid, message FROM ingestion_runs "
                "WHERE source = 'edgar_index' "
                "AND mode = 'rebuild_index' AND status = 'partial' "
                "ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            done = conn.execute(
                "SELECT max(rowid) FROM ingestion_runs WHERE source = 'edgar_index' "
                "AND status = 'ok'"
            ).fetchone()
            if (
                row is not None
                and f"rule_fingerprint: {fingerprint}" in str(row[2])
                and (done is None or done[0] is None or row[1] > done[0])
            ):
                last_partial = row[0]
    if last_partial is not None:
        quarters = tuple(q for q in quarters if f"{q[0]}Q{q[1]}" > last_partial)
    for chunk_number, (year, number) in enumerate(quarters, 1):
        batches: dict[str, _IndexBatch] = {}
        cursor = f"{year}Q{number}"
        if progress is not None:
            progress.phase(f"chunk {cursor}", chunk_number - 1, len(quarters))
        # The seed writes about 2 GB over ~135 chunks: read the floor before each one
        # (#2841). Stopping here writes no row (the disk is low) and leaves the
        # earlier partial rows, so a rerun resumes at this quarter.
        if not dry_run and (stop := _seed_floor_stop(settings, cursor, f"before {cursor}")):
            return stop

        def prepare_quarter(
            target: dict[str, _IndexBatch] = batches,
            quarter: tuple[int, int] = (year, number),
        ) -> None:
            target["current"] = _prepare_index(
                settings,
                filings,
                ensure_tz_aware_utc(clock(), field_name="clock()"),
                quarter_filter=quarter,
                dry_run=dry_run,
            )

        def write_quarter(
            conn: duckdb.DuckDBPyConnection,
            run_id: str,
            target: dict[str, _IndexBatch] = batches,
        ) -> tuple[int, str]:
            batch = target["current"]
            chunk_now = ensure_tz_aware_utc(clock(), field_name="clock()")
            added, counts = _write_index_state(conn, batch, chunk_now, run_id, mode="rebuild_index")
            return (
                added,
                f"{_index_head(settings, batch.provenance)}; "
                f"files_read: {len(batch.files)}; {counts}",
            )

        chunk = _run_source(
            "edgar_index",
            write_quarter,
            settings,
            ensure_tz_aware_utc(clock(), field_name="clock()"),
            clock,
            cursor,
            dry_run,
            mode="rebuild_index",
            prepare=prepare_quarter,
            success_status="partial",
        )
        if chunk.status != "partial":
            return IngestResult((chunk,))
        if progress is not None:
            progress.tick(chunk_number, len(quarters))

    if not dry_run and (stop := _seed_floor_stop(settings, "", "before the final publish")):
        return stop
    recorded = _Recorded(filings)
    final_snapshot: dict[str, str | int | None] = {}
    seed_touch: dict[str, Any] = {}

    def prepare_final() -> None:
        if progress is not None:
            progress.phase("prepare final")
        source = _unwrap(recorded)
        bind = getattr(source, "use_index", None)
        with open_read_only(settings, retry=True) as conn:
            final_snapshot["id"] = index_snapshot_id(conn)
            final_snapshot["writer"] = _writer_version(conn)
        if callable(bind):
            bind(cast(duckdb.DuckDBPyConnection, _IndexReadProxy(settings)))
        with _gc_paused():  # #4009: millions of live rows; each collection walks them all
            _prefetch(recorded, settings, dry_run=dry_run, progress=progress)
        # The first nightly diffs T320's inputs against this row (FSN periods,
        # the lag start, failures, filename-incomplete CIKs, the snapshot).
        state = _index_touch_state(settings, source, now, None, {}, SimpleNamespace(listings=()))
        seed_touch.update(
            {
                key: state[key]
                for key in ("failures", "fsn_periods", "lag_start", "filename_incomplete")
                if key in state
            }
        )

    def write_final(conn: duckdb.DuckDBPyConnection, run_id: str) -> tuple[int, str]:
        if progress is not None:
            progress.phase("final publish")
        if (
            index_snapshot_id(conn) != final_snapshot["id"]
            or _writer_version(conn) != final_snapshot["writer"]
        ):
            raise _IndexConflict("EDGAR index changed since the fetch snapshot; retry the run")
        source = _unwrap(recorded)
        bind = getattr(source, "use_index", None)
        if callable(bind):
            bind(conn)
        added, message = _ingest_filings(conn, settings, recorded, clock, run_id)
        touch = _touch_after_build(settings, source, seed_touch, recorded.filename_incomplete_ciks)
        index_run = SourceRun(
            "edgar_index",
            OK,
            0,
            _index_run_cursor(
                settings,
                f"{quarters[-1][0]}Q{quarters[-1][1]}" if quarters else last_partial or "",
                _snapshot_values(list(recorded._ask("companies_snapshot"))),
                touch,
            ),
            _index_run_message(settings, "index seed complete", 0),
        )
        _write_run(conn, uuid.uuid4().hex, now, clock(), index_run, "rebuild_index")
        return added, message

    try:
        final = _run_source(
            "edgar",
            write_final,
            settings,
            ensure_tz_aware_utc(clock(), field_name="clock()"),
            clock,
            "rebuild_index",
            dry_run,
            mode="rebuild_index",
            prepare=prepare_final,
        )
    finally:
        release = getattr(_unwrap(filings), "release_index", None)
        if callable(release):
            release()
    if fenced_out is not None:
        fenced_out |= recorded.fenced
    return IngestResult((final,))


# --- The additive statement backfill (#2826, plan T365) ----------------------

STATEMENT_BACKFILL = "statement_backfill"
_BACKFILL_CURSOR = re.compile(r"^statement_backfill;through=(\d{10});tags=([0-9a-f]+)$")


def statement_tags_digest(settings: Settings) -> str:
    """The digest a backfill chunk's cursor names: `statement_tags` (with each
    list's order, the precedence) and `statement_fact_units`."""
    edgar = settings.edgar
    encoded = json.dumps(
        [edgar.statement_tags, edgar.statement_fact_units], sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class _BackfillStart:
    """Where a backfill stands on one store read: the refusal, or the added
    names, the last committed CIK under today's digest and the last `ok`
    `edgar_index` row's cursor (its snapshot and touch values carry over)."""

    refusal: str | None
    added: tuple[str, ...] = ()
    through: str | None = None
    ok_cursor: Mapping[str, Any] = field(default_factory=dict)


def _statement_backfill_start(
    conn: duckdb.DuckDBPyConnection, settings: Settings
) -> _BackfillStart:
    """T365a's additive check against the last `ok` `edgar_index` row, then the
    resume point from this digest's `partial` rows written after it."""
    from tradepartner.store.build_fingerprint import (
        PER_NAME_KEYS,
        REVIEWED_LISTINGS_KEY,
        additive_statement_change,
        build_fingerprint,
    )

    seed = "EDGAR index has no completed seed; run --rebuild-index"
    if index_snapshot_id(conn) is None:
        return _BackfillStart(seed)
    row = conn.execute(
        "SELECT message, chunk_cursor, rowid FROM ingestion_runs WHERE source = 'edgar_index' "
        "AND status = 'ok' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return _BackfillStart(seed)
    found = re.search(r"rule_fingerprint: ([0-9a-f]+)", str(row[0]))
    try:
        cursor = json.loads(row[1])
    except (TypeError, ValueError):
        cursor = {}
    if not isinstance(cursor, dict):
        cursor = {}
    change = additive_statement_change(
        settings,
        {"hash": found.group(1) if found else None, "per_name": cursor.get("per_name") or {}},
    )
    if not change.ok:
        return _BackfillStart(change.refusal)
    stored = cursor.get("per_name") or {}
    current = build_fingerprint(settings).per_name
    if any(
        stored.get(key, [] if key == REVIEWED_LISTINGS_KEY else None) != current[key]
        for key in (*PER_NAME_KEYS, REVIEWED_LISTINGS_KEY)
    ):
        # Outside the hash, so T365a lets it through; the final row would absorb
        # it and the next nightly would never touch its CIKs.
        return _BackfillStart(
            "a per-name list changed since the last ok index row; revert it "
            "before the nightly, run the backfill, then apply it in its own nightly"
        )
    digest = statement_tags_digest(settings)
    through: str | None = None
    for (chunk_cursor,) in conn.execute(
        "SELECT chunk_cursor FROM ingestion_runs WHERE source = 'edgar_index' AND mode = ? "
        "AND status = 'partial' AND rowid > ? ORDER BY rowid",
        [STATEMENT_BACKFILL, row[2]],
    ).fetchall():
        parsed = _BACKFILL_CURSOR.match(str(chunk_cursor))
        if parsed is None or parsed.group(2) != digest:
            return _BackfillStart(
                "statement_backfill rows exist under another tag digest; "
                "run --rebuild-statement-facts, then --rebuild-index"
            )
        through = max(through or "", parsed.group(1))
    return _BackfillStart(None, change.added, through, cursor)


def statement_backfill_refusal(settings: Settings) -> str | None:
    """The backfill's refusal on a read-only store read, or `None`; the CLI
    asks it before migrating, so a refused backfill writes nothing."""
    if not Path(settings.store.path).is_file():
        return "EDGAR index has no completed seed; run --rebuild-index"
    with open_read_only(settings, retry=True) as conn:
        return _statement_backfill_start(conn, settings).refusal


def _bind_stored_stamps(source: object, conn: object, ciks: Collection[str]) -> None:
    """Stamps from `filing_index` alone: bind the adapter's stored-index reader
    (the adapter's statement-backfill mode refuses to read stamps without it)."""
    bind = getattr(source, "use_index", None)
    if callable(bind):  # a fixture source holds its own stamps
        bind(conn, touched_ciks=frozenset(ciks))


#: The adapter's statement-backfill counts (#2887), shown on the backfill's rows.
_BACKFILL_SOURCE_COUNTS = ("stamps_missing", "absent_carried")


def _backfill_counts(source: object) -> str:
    return "".join(
        f", statement_{name}: {int(value)}"
        for name in _BACKFILL_SOURCE_COUNTS
        if (value := getattr(source, f"statement_{name}", None)) is not None
    )


def statement_backfill_session(
    settings: Settings,
    filings: FilingSource,
    *,
    clock: Callable[[], datetime] = utc_now,
    dry_run: bool = False,
) -> IngestResult:
    """Run a statement backfill with an operator heartbeat."""
    with Progress("statement_backfill", settings) as progress:
        result = _statement_backfill_session(
            settings, filings, clock=clock, dry_run=dry_run, progress=progress
        )
        if result.runs[-1].status != OK:
            progress.fail()
        return result


def _statement_backfill_session(
    settings: Settings,
    filings: FilingSource,
    *,
    clock: Callable[[], datetime],
    dry_run: bool,
    progress: Progress,
) -> IngestResult:
    """`ingest --statement-backfill` (#2826, plan T365): fill `statement_facts`
    for added statement names without a rebuild.

    Before any write it refuses, naming `--rebuild-index`, unless the change
    since the last `ok` `edgar_index` row only adds names (T365a), and naming
    `--rebuild-statement-facts` when `partial` backfill rows of another tag
    digest follow that row. It then runs the per-CIK statement write
    (`_write_statement_facts`: insert-or-skip, never a delete) over every
    issuer CIK in CIK order, `edgar.statement_backfill_chunk_ciks` at a time,
    one transaction and one `partial` row per chunk, resuming after the last
    committed CIK of this digest; `ingest.min_free_disk_gb` is read before
    each chunk. The CLI builds the adapter in its statement-backfill mode
    (#2887): stamps from `filing_index` alone (an accession with no cached
    stamp is skipped and counted), FSN from the cached manifests, no
    `submissions.zip` read, no items refresh, no `facts` read, and the
    per-CIK companyfacts API only for a CIK the cached zip lacks or trails
    (a cached empty result for the same latest filing is carried forward).
    The final `ok` row carries what a nightly `edgar_index` row carries, so
    the gate opens on it only. A dry
    run rolls every chunk back and writes no row (the statement cache files
    the read fills stay). The CIKs are every stored non-benchmark security's,
    delisted ones included, a superset of the current master's issuers."""
    if not settings.edgar.statement_facts_enabled:
        raise ValueError(_REBUILD_NEEDS_SWITCH)
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    digest = statement_tags_digest(settings)

    def refused(message: str) -> IngestResult:
        return IngestResult((SourceRun("edgar_index", FAILED, 0, STATEMENT_BACKFILL, message),))

    if not Path(settings.store.path).is_file():
        return refused("EDGAR index has no completed seed; run --rebuild-index")
    with open_read_only(settings, retry=True) as conn:
        start = _statement_backfill_start(conn, settings)
        ciks = [
            cik
            for (cik,) in conn.execute(
                "SELECT DISTINCT cik FROM securities WHERE NOT benchmark ORDER BY cik"
            ).fetchall()
        ]
    if start.refusal is not None:
        return refused(start.refusal)
    if not start.added:
        return IngestResult(
            (SourceRun("edgar_index", OK, 0, STATEMENT_BACKFILL, "no added statement names"),)
        )
    from tradepartner.adapters.edgar_source import EdgarFilingSource

    source = _unwrap(filings)
    if isinstance(source, EdgarFilingSource) and not source._statement_backfill:
        # #2873: only the adapter's backfill mode reads local caches (it may
        # still ask the per-CIK companyfacts API); any other mode would fetch more.
        raise ValueError("statement_backfill needs the EDGAR adapter in statement-backfill mode")
    remaining = [cik for cik in ciks if start.through is None or cik > start.through]
    size = settings.edgar.statement_backfill_chunk_ciks
    total = StatementCounts()
    through = start.through
    for first in range(0, len(remaining), size):
        chunk = remaining[first : first + size]
        progress.phase(f"statement CIKs {chunk[0]} to {chunk[-1]}", first, len(remaining))
        cursor = f"{STATEMENT_BACKFILL};through={chunk[-1]};tags={digest}"
        if not dry_run and (refusal := ingest_floor_refusal(settings)) is not None:
            return IngestResult(
                (SourceRun("edgar_index", FAILED, 0, cursor, f"{refusal} (before {chunk[0]})"),)
            )
        recorded = _Recorded(filings)
        tallies: list[StatementCounts] = []

        def prepare(recorded: _Recorded = recorded, chunk: list[str] = chunk) -> None:
            _bind_stored_stamps(source, _IndexReadProxy(settings), chunk)
            for cik in chunk:
                recorded.statement_facts(cik)
            validation = getattr(source, "validation_failures", None)
            if validation is not None:
                counted = {label: getattr(source, name, 0) for name, label in _EMPTY_COUNTS}
                validation.raise_if_any(settings, counted)
            recorded.frozen = True

        def write(
            conn: duckdb.DuckDBPyConnection,
            _run_id: str,
            recorded: _Recorded = recorded,
            chunk: list[str] = chunk,
            tallies: list[StatementCounts] = tallies,
            expected: str | None = start.through if dry_run else through,
        ) -> tuple[int, str]:
            again = _statement_backfill_start(conn, settings)
            if again.refusal is not None or again.through != expected:
                raise _IndexConflict("the store changed since the backfill read; retry the run")
            _bind_stored_stamps(source, conn, chunk)
            counts = _write_statement_facts(
                conn, recorded, chunk, ensure_tz_aware_utc(clock(), field_name="clock()"),
                rebuild=False,
            )  # fmt: skip
            tallies.append(counts)
            message = f"{counts.message(source)}{_backfill_counts(source)}"
            return counts.added, f"statement_backfill_ciks: {len(chunk)}{message}"

        run = _run_source(
            "edgar_index",
            write,
            settings,
            ensure_tz_aware_utc(clock(), field_name="clock()"),
            clock,
            cursor,
            dry_run,
            mode=STATEMENT_BACKFILL,
            prepare=prepare,
            success_status="partial",
        )
        if run.status != "partial":
            return IngestResult((run,))
        total.add(tallies[-1])
        through = chunk[-1]
        progress.tick(min(first + size, len(remaining)), len(remaining))

    def write_final(conn: duckdb.DuckDBPyConnection, _run_id: str) -> tuple[int, str]:
        again = _statement_backfill_start(conn, settings)
        # A dry run's chunks were rolled back, so the store still ends at the start.
        if again.refusal is not None or again.through != (start.through if dry_run else through):
            raise _IndexConflict("the store changed since the backfill read; retry the run")
        counts = (
            f"statement backfill complete; added_names: {len(start.added)}"
            f"{total.message(source)}{_backfill_counts(source)}"
        )
        return 0, _index_run_message(settings, counts, 0)

    snapshot = {
        cik: frozenset(tuple(pair) for pair in pairs)
        for cik, pairs in (start.ok_cursor.get("snapshot") or {}).items()
    }
    final_cursor = _index_run_cursor(
        settings,
        f"{STATEMENT_BACKFILL};through={through or ''};tags={digest}",
        snapshot,
        start.ok_cursor.get("touch") or {},
    )
    progress.phase("statement final")
    final = _run_source(
        "edgar_index", write_final, settings, now, clock, final_cursor, dry_run,
        mode=STATEMENT_BACKFILL,
    )  # fmt: skip
    return IngestResult((final,))


def _fence_set(recorded: _Recorded) -> tuple[frozenset[str], int, int]:
    """The CIKs to fence, how many accessions failed this run, and how many of
    those map to no CIK (#3550). Only this run's pending failures and filename
    fetch failures count: a quarantined failure of an earlier day (accepted or
    not) already keeps its CIK's rows as stored and must not freeze them again."""
    source = _unwrap(recorded)
    pending: Mapping[str, Any] = getattr(source, "_pending_failures", {})
    fetch_failed = set(getattr(source, "filename_fetch_failed_ciks", ()))
    fetch_failed |= set(getattr(source, "item_failed_ciks", ()))  # #3822
    # A combined filing is listed under several issuer CIKs: every one is fenced.
    by_accession: dict[str, set[str]] = defaultdict(set)
    for entry in recorded.filing_index(None) if pending else ():
        by_accession[entry.accession].add(entry.cik)
    mapped = {cik for a in pending for cik in by_accession.get(a, ())}
    unmapped = sum(1 for a in pending if a not in by_accession)
    return frozenset(mapped | fetch_failed), len(pending), unmapped


def _check_source_failures(source: object, *, dry_run: bool, fence: bool) -> tuple[str, ...]:
    """T11h's failure check on `source` (`check_failures`, when it has one), before
    the lock; on a failed non-dry check, `record_failed_check` first (see `_prefetch`).

    With `fence` on and a source that splits its reasons (`outage_reasons`,
    `filing_reasons`, #3550): an outage reason still fails the run, as does
    any other failure of the check; filing-rule reasons alone do not raise,
    they are returned for the caller to fence the failed filings' CIKs, and
    `record_failed_check` is not called (`record_failures` runs after the
    commit, as on any ok run). Returns `()` when nothing is fenced."""
    check_failures = getattr(source, "check_failures", None)
    if check_failures is None:
        return ()
    outage = getattr(source, "outage_reasons", None)
    filing = getattr(source, "filing_reasons", None)
    if fence and callable(outage) and callable(filing) and not outage():
        reasons = tuple(filing())
        if reasons:
            return reasons
    try:
        check_failures()
    except Exception as check_error:
        record = getattr(source, "record_failed_check", None)
        if record is not None and not dry_run:
            try:
                record()
            except Exception as record_error:
                raise RuntimeError(
                    f"{check_error}; recording the failures also failed: "
                    f"{type(record_error).__name__}: {record_error}"
                ) from record_error
        raise
    return ()


def _fetch_and_gate(
    recorded: _Recorded, settings: Settings, *, progress: Progress | None = None
) -> None:
    """The fetch pass into `recorded`, then the input-validation gate (#578)
    on the source under it: when the source exposes `validation_failures`
    and anything was recorded, `InputValidationError` names them all, also
    when the pass itself raised afterwards (named and chained). With
    nothing recorded, the pass's own error propagates unchanged."""
    source = _unwrap(recorded)
    validation = getattr(source, "validation_failures", None)

    def gate(stopped_by: BaseException | None = None) -> None:
        if validation is not None:
            counted = {label: getattr(source, attribute, 0) for attribute, label in _EMPTY_COUNTS}
            validation.raise_if_any(settings, counted, stopped_by=stopped_by, fenced=True)

    try:
        _build_filings(recorded, settings, _FETCH_PASS, fetch=True, progress=progress)
    except Exception as error:
        gate(stopped_by=error)  # raises when anything was recorded
        raise
    gate()


#: The source's counts of empty `{}` payloads (#566, #576): counted, never
#: failed, and shown next to a failed validation's list (#578).
_EMPTY_COUNTS: tuple[tuple[str, str], ...] = (
    ("facts_bulk_empty", "empty bulk facts"),
    ("submissions_bulk_empty", "empty bulk submissions"),
    ("facts_api_empty", "empty API facts"),
    ("submissions_api_empty", "empty API submissions"),
)


@dataclass(frozen=True)
class FilingWindow:
    """The SEC forms current step's filing dates (#4096): `since` to `until`
    inclusive, `until` open (`None`) for the nightly. Filing dates only select
    which filings are read; every stored row still takes its acceptance stamp as
    `known_at`."""

    since: date
    until: date | None = None

    def label(self) -> str:
        """`since..until` (`since..` when open), for cursors and run messages."""
        return f"{self.since.isoformat()}..{'' if self.until is None else self.until.isoformat()}"

    def bounds(self) -> tuple[date, date | None]:
        """The `(since, until)` pair the adapter's 13D scan takes."""
        return self.since, self.until


def current_window(settings: Settings, now: datetime) -> FilingWindow:
    """The nightly's window: `events.sec_forms_current_days` New York days back
    from `now`, open-ended (#4096). Filings already stored are skipped, so the
    overlap only retries what an earlier night missed."""
    day = _ny_date(now)
    return FilingWindow(day - timedelta(days=settings.events.sec_forms_current_days))


@dataclass(frozen=True)
class SecFormWrite:
    """Per-accession ownership write counts for the ingestion run message."""

    added: int = 0
    changed: int = 0
    not_yet_known: int = 0


def _sec_form_rows(
    filing: SecFormFiling, *, ingested_at: datetime, source: str
) -> dict[str, list[Row]]:
    """The `sec_filing_events` and `sec_form4_transactions` rows of one accession,
    as `write_sec_form_accession` inserts them (and T348's manifest digests them)."""
    common: Row = {
        "accepted_at": filing.accepted_at,
        "known_at": filing.accepted_at,
        "ingested_at": ingested_at,
        "source": source,
        "provenance": "filing",
    }
    return {
        "sec_filing_events": [
            {
                "accession": filing.accession,
                "form": filing.form,
                "filed_date": filing.filed_date,
                "subject_cik": subject,
                "filer_cik": filer,
                **common,
            }
            for subject in filing.subject_ciks
            for filer in filing.filer_ciks
        ],
        "sec_form4_transactions": [
            {"accession": filing.accession, **asdict(transaction), **common}
            for transaction in filing.transactions
        ],
    }


def write_sec_form_accession(
    conn: duckdb.DuckDBPyConnection,
    filing: SecFormFiling,
    *,
    ingested_at: datetime,
    source: str | None = None,
    stored: set[str] | None = None,
) -> SecFormWrite:
    """Write one ownership accession atomically, refusing any differing re-read.

    The caller fetches and parses before opening the store. This one-accession
    seam is also the writer for T307d's selected Form 4 route. `stored`, when
    given, is every accession with a row in either table (the caller read it in
    this transaction): an accession outside it is inserted with no read of the
    tables, and is added to it (#2624; the backfill's reads scanned both tables
    once per accession).
    """
    ingested_at = ensure_tz_aware_utc(ingested_at, field_name="ingested_at")
    if filing.accepted_at > ingested_at:
        return SecFormWrite(not_yet_known=1)
    if source is None:
        source = (
            "sec_form4_xml"
            if filing.form in ("4", "4/A")
            else "sec_13d_xml"
            if filing.form.startswith("SCHEDULE")
            else "sec_13d_sgml"
        )
    wanted = _sec_form_rows(filing, ingested_at=ingested_at, source=source)
    event_rows = wanted["sec_filing_events"]
    transaction_rows = wanted["sec_form4_transactions"]
    with atomic(conn):
        existing: dict[str, list[Row]] = {table: [] for table in wanted}
        for table in wanted if stored is None or filing.accession in stored else ():
            if table == "sec_filing_events" and filing.form not in ("4", "4/A"):
                if len(filing.subject_ciks) != 1:
                    raise ValueError("write each 13D subject separately")
                cursor = conn.execute(
                    "SELECT * FROM sec_filing_events WHERE accession = ? AND subject_cik = ?",
                    [filing.accession, filing.subject_ciks[0]],
                )
            else:
                cursor = conn.execute(
                    f"SELECT * FROM {table} WHERE accession = ?", [filing.accession]
                )
            columns = [column[0] for column in cursor.description]
            existing[table] = [
                dict(zip(columns, values, strict=True)) for values in cursor.fetchall()
            ]
        if any(existing.values()):

            def comparable(rows: list[Row]) -> list[tuple[tuple[str, Any], ...]]:
                return sorted(
                    (
                        tuple(
                            sorted(
                                (key, value) for key, value in row.items() if key != "ingested_at"
                            )
                        )
                        for row in rows
                    ),
                    key=repr,
                )

            if all(
                comparable(existing[table]) == comparable(rows) for table, rows in wanted.items()
            ):
                return SecFormWrite()
            return SecFormWrite(changed=1)
        for table, rows in wanted.items():
            if not rows:
                continue
            columns = list(rows[0])
            names = ", ".join(columns)
            placeholders = ", ".join("?" for _ in columns)
            conn.executemany(
                f"INSERT INTO {table} ({names}) VALUES ({placeholders})",
                [[row[column] for column in columns] for row in rows],
            )
        if stored is not None:
            stored.add(filing.accession)
    return SecFormWrite(added=len(event_rows) + len(transaction_rows))


def _stored_xml_form4_transactions(
    conn: duckdb.DuckDBPyConnection, accessions: set[str]
) -> dict[str, tuple[Form4Transaction, ...]]:
    """Read the stored XML accessions' transaction rows in one table pass."""
    if not accessions:
        return {}
    columns = ", ".join(item.name for item in fields(Form4Transaction))
    rows = conn.execute(
        f"SELECT accession, {columns} FROM sec_form4_transactions "
        "WHERE accession IN (SELECT UNNEST(?))",
        [sorted(accessions)],
    ).fetchall()
    grouped: dict[str, list[Form4Transaction]] = defaultdict(list)
    for accession, *values in rows:
        grouped[accession].append(Form4Transaction(*values))
    return {accession: tuple(items) for accession, items in grouped.items()}


#: Parser versions a Form 4 manifest entry names (plan T348).
_FORM4_XML_PARSER = f"sec_forms_parser={SEC_FORMS_PARSER_VERSION}"
_FORM4_BULK_PARSER = f"bulk_reader={BULK_READER_VERSION}"


def _write_outcome(tally: SecFormWrite) -> str:
    if tally.added:
        return "added"
    if tally.changed:
        return "changed_refused"
    return "not_yet_known" if tally.not_yet_known else "unchanged"


class _Form4Provenance:
    """One Form 4 writer run's raw retention and provenance manifest (plan T348,
    #2755; ADR 0028 rules 1 and 2; spec amendment #2714 items 1 and 5).

    Exists only while the raw archive is on (`start` returns `None` when its
    root is unset, and the Form 4 step then runs as before).
    `keep_xml` archives each fetched XML body before it is parsed; `keep_zip`
    archives each insider zip whose SHA-256 is new, before any derived write.
    `finish` writes the run's one manifest (`form4_archive.build_manifest`) and
    fixes its digest; the quarter rows and the enclosing `edgar` or `sec_forms`
    writer row cite it, in the same transaction. Every archive error propagates,
    so a refused write fails the source run and its rows roll back.

    An accession fetched more than once in the run (an order sample, then the XML
    route) keeps every body. The latest fetch is the one being parsed, so the
    entry that writes or compares rows takes it; each earlier fetch is entered as
    `not_written`, with no rows. Every hash is in the manifest, and a stored row
    still matches exactly one entry (`find_entry`'s rule).

    A recorder started inside a dry-run chunk (`dry_run`) writes nothing to the
    archive, neither body nor manifest: it hashes what it would keep and reports
    the count and bytes (`dry_run_clause`), and no run message names a digest."""

    def __init__(
        self, settings: Settings, run_id: str, writer: str, mode: str, *, dry_run: bool = False
    ) -> None:
        self.settings = settings
        self.run_id = run_id
        self.writer = writer
        self.mode = mode
        self.dry_run = dry_run
        self.entries: list[dict[str, object]] = []
        self.zips: dict[Quarter, RawInput] = {}
        self.fetched: dict[str, list[RawInput]] = {}
        #: A dry run's would-be archive writes: body hash to size, and the manifest's size.
        self.would_keep: dict[str, int] = {}
        self.would_manifest_bytes = 0
        self.digest: str | None = None
        #: Rule 5 review markers (T351): carried from the latest manifest or new this run.
        self.markers: list[dict[str, object]] = []
        self.markers_carried = False

    @classmethod
    def start(
        cls, settings: Settings, *, run_id: str, writer: str, mode: str = "backfill"
    ) -> _Form4Provenance | None:
        """A recorder for writer run `run_id` (source `writer`, run mode `mode`), or
        `None` with the archive off. Inside a dry-run chunk it keeps nothing."""
        if not raw_archive.archive_on(settings):
            return None
        return cls(settings, run_id, writer, mode, dry_run=_DRY_RUN.get())

    def _keep(self, body: bytes) -> str:
        """Archive `body` (a dry run only notes it, if not held) and return its hash."""
        if not self.dry_run:
            return raw_archive.archive_body(self.settings, body).sha256
        sha256 = hashlib.sha256(body).hexdigest()
        if sha256 not in self.would_keep and not raw_archive.is_archived(self.settings, sha256):
            self.would_keep[sha256] = len(body)
        return sha256

    def keep_xml(self, accession: str, fetched: FetchedXml) -> None:
        """`EdgarFilingSource.form4_xml_keeper`: keep the body before it is parsed."""
        sha256 = self._keep(fetched.body)
        self.fetched.setdefault(accession, []).append(
            RawInput(sha256, fetched.url, fetched.fetched_at, _FORM4_XML_PARSER)
        )

    def keep_zip(self, quarter: Quarter, digest: str) -> None:
        """Keep the quarter's insider zip by hash unless that hash is held."""
        if not raw_archive.is_archived(self.settings, digest):
            kept = self._keep(insider_zip_path(self.settings, quarter).read_bytes())
            if kept != digest:
                raise RuntimeError(
                    f"insider zip {quarter.year}q{quarter.number} changed while it was "
                    f"kept ({kept} is not the checked {digest}); rerun"
                )
        url, fetched_at = insider_zip_fetch(self.settings, quarter, digest)
        self.zips[quarter] = RawInput(digest, url, fetched_at, _FORM4_BULK_PARSER)

    def set_markers(self, accessions: Collection[str], new: Sequence[dict[str, object]]) -> None:
        """Replace the markers of `accessions` with `new` (a recheck's or a fresh
        comparison's result); every other marker stays as carried."""
        self.markers = [m for m in self.markers if m["accession"] not in accessions]
        self.markers.extend(new)

    def xml_input(self, accession: str) -> RawInput:
        """The kept XML of an accession about to be written or compared: its latest
        fetch, the body just parsed."""
        if not self.fetched.get(accession):
            raise RuntimeError(f"Form 4 XML {accession} was not kept before parse")
        return self.fetched[accession][-1]

    def record(
        self,
        accession: str,
        row_source: str,
        quarter: Quarter | None,
        outcome: str,
        rows: Mapping[str, Sequence[Row]],
    ) -> None:
        """One input's entry; an XML input leaves the fetched set once recorded."""
        if row_source == XML_SOURCE:
            raw = self.xml_input(accession)
            self.fetched[accession].pop()
            if not self.fetched[accession]:
                del self.fetched[accession]
        elif quarter is None:
            raise ValueError("a bulk entry names its quarter")
        else:
            raw = self.zips[quarter]
        self.entries.append(
            manifest_entry(
                accession=accession,
                row_source=row_source,
                quarter=None if quarter is None else f"{quarter.year}q{quarter.number}",
                raw=raw,
                outcome=outcome,
                rows=rows,
            )
        )

    def finish(self) -> str:
        """Write the run's manifest once and return its digest. A fetched XML that
        wrote nothing (an order sample, a refused parse, an earlier fetch of an
        accession fetched again) is entered as such. A dry run writes no manifest;
        the digest is then the hash of the bytes it would write, cited nowhere."""
        if self.digest is None:
            for accession in sorted(self.fetched):
                while accession in self.fetched:
                    self.record(accession, XML_SOURCE, None, "not_written", {})
            zips = [
                {
                    "quarter": f"{quarter.year}q{quarter.number}",
                    "sha256": raw.sha256,
                    "url": raw.url,
                    "fetched_at": None if raw.fetched_at is None else raw.fetched_at.isoformat(),
                    "parser_version": raw.parser_version,
                }
                for quarter, raw in sorted(self.zips.items())
            ]
            body = build_manifest(
                run_id=self.run_id,
                source=self.writer,
                mode=self.mode,
                entries=[*self.entries, *self.markers],
                zips=zips,
            )
            if self.dry_run:
                self.would_manifest_bytes = len(body)
                self.digest = hashlib.sha256(body).hexdigest()
            else:
                self.digest = raw_archive.archive_manifest(self.settings, body).sha256
        return self.digest

    def dry_run_clause(self) -> str:
        """What a dry run would have kept: new raw bodies, their bytes, and the manifest."""
        self.finish()
        return (
            f"; raw_archive_would_keep_bodies: {len(self.would_keep)}, "
            f"raw_archive_would_keep_bytes: {sum(self.would_keep.values())}, "
            f"raw_archive_would_keep_manifest_bytes: {self.would_manifest_bytes}"
        )


def _provenance_clause(provenance: _Form4Provenance | None) -> str:
    """`; provenance_sha256=<hex>; form4_compare_markers=N` for a writer message, placed
    by the caller before any text `ingest.max_message_chars` can cut; empty with the
    archive off.
    A dry run names no digest (no manifest was written) and reports what it would keep."""
    if provenance is None:
        return ""
    if provenance.dry_run:
        return provenance.dry_run_clause()
    digest = provenance.finish()
    # The unresolved-marker count rides beside the digest so no later cut removes it:
    # `_recorded_marker_count` reads it when the manifest itself is unreadable.
    unresolved = len({m["accession"] for m in provenance.markers if m["status"] == "unresolved"})
    return f"; {PROVENANCE_KEY}={digest}; form4_compare_markers={unresolved}"


def _form4_manifests(
    conn: duckdb.DuckDBPyConnection, settings: Settings, counts: Counter[str]
) -> list[dict[str, Any]]:
    """Every Form 4 writer run's manifest that its run row names, newest writer
    first: the source of the held XML hashes and of the accessions already
    rechecked against a zip hash (#2714 item 5). Read only when a changed zip
    has held XML to recheck. Only manifests are read, never a raw body; a missing
    or offline one is counted and passed over, so its accessions compare by rows
    alone and are rechecked once more."""
    manifests: list[dict[str, Any]] = []
    runs = conn.execute(
        "SELECT message FROM ingestion_runs WHERE source IN ('edgar', 'sec_forms') "
        "AND mode = 'backfill' ORDER BY started_at DESC, finished_at DESC NULLS LAST"
    ).fetchall()
    for (message,) in runs:
        digest = message_digest(message)
        if digest is None:
            continue
        try:
            manifests.append(parse_manifest(raw_archive.read_manifest(settings, digest)))
        except (raw_archive.RawArchiveMissingError, raw_archive.RawArchiveOfflineError):
            counts["sec_forms_provenance_manifest_unread"] += 1
    return manifests


def _latest_form4_manifest(
    conn: duckdb.DuckDBPyConnection, settings: Settings, counts: Counter[str]
) -> dict[str, Any] | None:
    """The newest committed Form 4 writer run's manifest, and no older one (#2714
    item 6): the markers an offline nightly run needs are copied forward into it, so
    older manifests may be absent. A missing or offline one is counted."""
    runs = conn.execute(
        "SELECT message FROM ingestion_runs WHERE source IN ('edgar', 'sec_forms') "
        "AND mode = 'backfill' AND status <> 'failed' "
        "ORDER BY started_at DESC, finished_at DESC NULLS LAST"
    ).fetchall()
    for (message,) in runs:
        digest = message_digest(message)
        if digest is None:
            continue
        try:
            return parse_manifest(raw_archive.read_manifest(settings, digest))
        except (raw_archive.RawArchiveMissingError, raw_archive.RawArchiveOfflineError):
            counts["sec_forms_provenance_manifest_unread"] += 1
            return None
    return None


_MARKERS_FIELD = re.compile(r"\bform4_compare_markers=(\d+)")


def _recorded_marker_count(conn: duckdb.DuckDBPyConnection) -> int:
    """The unresolved markers the latest committed Form 4 writer run recorded in its
    message (`form4_compare_markers=N`); 0 when that run (or none) carries no field."""
    for (message,) in conn.execute(
        "SELECT message FROM ingestion_runs WHERE source IN ('edgar', 'sec_forms') "
        "AND mode = 'backfill' AND status <> 'failed' "
        "ORDER BY started_at DESC, finished_at DESC NULLS LAST"
    ).fetchall():
        if message_digest(message) is None:
            continue
        found = _MARKERS_FIELD.search(message or "")
        return int(found.group(1)) if found else 0
    return 0


def _carry_markers(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    provenance: _Form4Provenance | None,
    counts: Counter[str],
) -> None:
    """Copy the unresolved rule 5 markers of the latest committed manifest into this
    writer's recorder, once, whatever the threshold or whether the Form 4 step runs, so
    no newer manifest drops them. An unreadable latest manifest (offline in iCloud, say)
    fails the run, whatever the threshold, when that run's message recorded markers,
    rather than let a marker-less manifest become the latest; if it recorded none (or no
    field) nothing can be lost, so the run proceeds with the unread count (a failed
    run's manifest is not a chain head: its rows rolled back)."""
    if provenance is None or provenance.markers_carried:
        return
    provenance.markers_carried = True
    before = counts["sec_forms_provenance_manifest_unread"]
    provenance.markers = unresolved_markers(_latest_form4_manifest(conn, settings, counts))
    if counts["sec_forms_provenance_manifest_unread"] > before and _recorded_marker_count(conn):
        raise RuntimeError(
            "the latest Form 4 manifest is unreadable, so its review markers cannot be "
            "copied forward; restore it before this writer publishes a new manifest"
        )


def _bulk_run_fields(message: str | None) -> dict[str, str]:
    """The `key=value` fields of one `sec_insider_bulk` run message, split on `;`."""
    return dict(part.strip().split("=", 1) for part in (message or "").split(";") if "=" in part)


def _write_form4_bulk(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    source: EdgarFilingSource,
    subjects: frozenset[str],
    now: datetime,
    *,
    provenance: _Form4Provenance | None = None,
    window: FilingWindow | None = None,
) -> tuple[int, str]:
    """Select the subject issuers' Form 4 index rows and run the bulk route.

    The owner's CLI entry is ``ingest --source edgar --backfill --since DATE``.
    The switch is off by default. Its run message gives the plan and progress.
    With the raw archive on, `provenance` is the enclosing writer run's recorder
    (plan T348): fetched XML is kept before parse and its manifest is written
    before the quarter rows; a missing recorder is refused rather than letting a
    fetch go unkept.
    """
    if provenance is None and raw_archive.archive_on(settings):
        raise ValueError("the Form 4 step with the raw archive on needs its writer's provenance")
    if settings.events.form4_compare_threshold is not None and provenance is None:
        raise ValueError(
            "events.form4_compare_threshold needs the raw archive: its review markers "
            "live in the writer's provenance manifest"
        )
    bulk_trusted = sorted(
        name for name, src in settings.events.form4_compare_trusted.items() if src == "bulk"
    )
    if settings.events.form4_compare_threshold is not None and bulk_trusted:
        # #2994: such a row would be stored as `sec_form4_xml` under the XML body's hash,
        # which no re-derive from the kept XML reproduces. `EventsConfig` refuses the pair
        # at load; this backstops settings built without validation (`model_copy`).
        raise ValueError(
            f"events.form4_compare_trusted has fields trusted to the bulk set {bulk_trusted}; "
            "with events.form4_compare_threshold set their rows would be stored under the "
            "XML's provenance (#2994), so the Form 4 step refuses them"
        )
    previous = getattr(source, "form4_xml_keeper", None)
    source.form4_xml_keeper = None if provenance is None else provenance.keep_xml
    try:
        return _form4_bulk(conn, settings, source, subjects, now, provenance, window)
    finally:
        source.form4_xml_keeper = previous


def _form4_bulk(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    source: EdgarFilingSource,
    subjects: frozenset[str],
    now: datetime,
    provenance: _Form4Provenance | None,
    window: FilingWindow | None = None,
) -> tuple[int, str]:
    """`_write_form4_bulk`'s work, with the XML keeper set. `window` (#4096) keeps
    only the Form 4 filings filed inside it and writes no `sec_insider_bulk`
    quarter row: a window is part of a quarter, never its completion record; its
    per-quarter figures go in the returned message instead."""
    from tradepartner.adapters import edgar_raw

    rule5 = Rule5(declaration_from(settings.events))
    manifest_counts: Counter[str] = Counter()
    _carry_markers(conn, settings, provenance, manifest_counts)  # before any early return
    marked = frozenset(
        str(m["accession"])
        for m in (provenance.markers if provenance else [])
        if m["status"] == "unresolved"
    )
    start = settings.events.sec_forms_backfill_start
    until: date | None = None
    if window is not None:
        start, until = max(start, window.since), window.until
    latest = quarter_of(now.date())
    quarters = [
        (year, number)
        for year in range(start.year, latest.year + 1)
        for number in range(1, 5)
        if (start.year, (start.month - 1) // 3 + 1)
        <= (year, number)
        <= (latest.year, latest.number)
    ]
    candidates: dict[str, list[Form4IndexRow]] = defaultdict(list)
    for _quarter, row in source._rows(quarters, (latest.year, latest.number)):
        if (
            row.form in ("4", "4/A")
            and row.form in settings.events.sec_forms
            and row.cik in subjects
            and row.filed_on >= start
            and (until is None or row.filed_on <= until)
        ):
            entry = (row.accession, row.cik, row.form, row.filed_on)
            if entry not in candidates[row.accession]:
                candidates[row.accession].append(entry)
    if not candidates:
        return 0, "Form 4 bulk: 0 selected, 0 requests, 0 remaining"
    # One quarter's bulk set in memory at a time (#2624): the plan reads each
    # quarter once and releases it; the route reads it again from the zip the
    # plan validated, with no request. Keep all index rows of an accession in
    # one quarter even when their filing dates disagree.
    by_quarter: dict[Quarter, dict[str, list[Form4IndexRow]]] = defaultdict(dict)
    accession_quarters: dict[str, Quarter] = {}
    for accession, rows in candidates.items():
        quarter = quarter_of(rows[0][3])
        accession_quarters[accession] = quarter
        by_quarter[quarter][accession] = rows
    filing_quarters = set(by_quarter)
    started = time.monotonic()
    _LOGGER.info(
        "Form 4 bulk planning: %d candidates across %d quarters",
        len(candidates),
        len(filing_quarters),
    )
    stored = {
        accession: stored_source
        for accession, stored_source in conn.execute(
            "SELECT DISTINCT accession, source FROM sec_filing_events WHERE form IN ('4', '4/A')"
        ).fetchall()
    }
    completed: dict[str, str] = {}
    for cursor, message in conn.execute(
        "SELECT chunk_cursor, message FROM ingestion_runs "
        "WHERE source='sec_insider_bulk' AND status IN ('ok', 'partial') "
        "ORDER BY finished_at NULLS FIRST, started_at, run_id"
    ).fetchall():
        parts = _bulk_run_fields(message)
        # Older rows only recorded the loaded digest. New rows explicitly carry
        # the last digest checked, including "none" when there was no prior check.
        digest = parts.get("checked_sha256", parts.get("zip_sha256"))
        if digest is None:
            completed.pop(cursor, None)
        else:
            completed[cursor] = digest
    load_counts: Counter[str] = Counter()
    digests: dict[Quarter, str] = {}
    unreadable: set[Quarter] = set()
    published: set[Quarter] = set()
    selected: dict[str, list[Form4IndexRow]] = {}
    queued_by_quarter: dict[Quarter, list[Form4IndexRow]] = {}
    skip: set[str] = set()
    multi_owner_stored: Counter[Quarter] = Counter()
    rechecks: dict[Quarter, list[Form4IndexRow]] = defaultdict(list)
    stamp_work: list[Form4IndexRow] = []
    cross_route_disagree = samples = xml_expected = 0
    for quarter in sorted(filing_quarters):
        loaded, quarter_digests, quarter_counts, bad = load_bulk_quarters(
            {quarter}, settings=settings, client=source._client
        )
        load_counts.update(quarter_counts)
        unreadable.update(bad)
        digests.update(quarter_digests)
        if provenance is not None:
            for loaded_quarter, loaded_digest in quarter_digests.items():
                provenance.keep_zip(loaded_quarter, loaded_digest)  # before any derived write
        quarter_bulk = loaded.get(quarter)
        if quarter_bulk is not None:
            published.add(quarter)
        chosen: list[str] = []
        for accession, rows in by_quarter.get(quarter, {}).items():
            bulk_record = (
                quarter_bulk.accessions.get(accession) if quarter_bulk is not None else None
            )
            if bulk_record is not None:
                if bulk_record.issuer_cik is not None and bulk_record.issuer_cik not in subjects:
                    continue
                # A Form 4 can also be indexed under a reporting owner's CIK. The
                # published data set names the issuer; use that row, irrespective
                # of index order, and never stamp from the owner's payload.
                issuer_rows = [row for row in rows if row[1] == bulk_record.issuer_cik]
                selected[accession] = issuer_rows or rows
            else:
                # For an unpublished or bulk-missing accession, the XML parser
                # checks issuer identity; try each subject-index candidate.
                selected[accession] = rows
            chosen.append(accession)
        queued_by_quarter[quarter] = [row for accession in chosen for row in selected[accession]]
        # One read per quarter, freed with the quarter (#2681), not one per accession.
        xml_saved = _stored_xml_form4_transactions(
            conn,
            {
                accession
                for accession in chosen
                if stored.get(accession) == "sec_form4_xml"
                and quarter_bulk is not None
                and accession in quarter_bulk.accessions
            },
        )
        for accession in chosen:
            stored_source = stored.get(accession)
            if stored_source == "sec_form4_xml":
                accession_bulk = (
                    quarter_bulk.accessions.get(accession) if quarter_bulk is not None else None
                )
                if (
                    accession_bulk is not None
                    and not accession_bulk.identity_bad
                    and not accession_bulk.order_bad
                ):
                    xml_rows = xml_saved.get(accession, ())
                    if not rows_agree(accession_bulk.transactions, xml_rows):
                        cross_route_disagree += 1
                # Rule 4 (#2714 item 5): a held XML accession makes no request, unless
                # its quarter's zip hash changed from a recorded check (archive on):
                # then it is rechecked once, outside the route.
                if (
                    provenance is not None
                    and accession_bulk is not None
                    and zip_changed(
                        completed.get(f"{quarter.year}q{quarter.number}"), digests.get(quarter)
                    )
                ):
                    rechecks[quarter].append(selected[accession][0])
                    xml_expected += 1
                skip.add(accession)
            elif stored_source == "sec_insider_bulk":
                stored_multi_owner = (
                    settings.events.form4_multi_owner_xml
                    and quarter_bulk is not None
                    and (record := quarter_bulk.accessions.get(accession)) is not None
                    and len(set(record.filer_ciks)) > 1
                )
                if stored_multi_owner:
                    # #2720 releases stored bulk roles after the owner reviews them.
                    multi_owner_stored[quarter] += 1
                if stored_multi_owner or (
                    digests.get(quarter) is not None
                    and completed.get(f"{quarter.year}q{quarter.number}") == digests[quarter]
                ):
                    skip.add(accession)
        pending = [row for row in queued_by_quarter[quarter] if row[0] not in skip]
        state = quarter_state(quarter, downloaded=quarter_bulk is not None, run_date=now.date())
        if quarter not in unreadable and state is not QuarterState.MISSING:
            stamp_work.extend(pending)
        if (
            quarter_bulk is not None
            and not order_check_path(settings, quarter, digests[quarter]).exists()
        ):
            eligible = sum(
                1
                for accession, cik, _form, _filed in pending
                if accession in quarter_bulk.accessions
                and quarter_bulk.accessions[accession].issuer_cik == cik
                and not quarter_bulk.accessions[accession].identity_bad
                and not quarter_bulk.accessions[accession].order_bad
                and (
                    not settings.events.form4_multi_owner_xml
                    or len(set(quarter_bulk.accessions[accession].filer_ciks)) == 1
                )
                and len(quarter_bulk.accessions[accession].rows) >= 2
            )
            samples += min(settings.events.form4_bulk_order_sample, eligible)
        if quarter not in unreadable and state is not QuarterState.MISSING:
            for accession, _cik, form, filed in pending:
                candidate = (
                    quarter_bulk.accessions.get(accession) if quarter_bulk is not None else None
                )
                if (
                    accession in marked
                    or (
                        settings.events.form4_multi_owner_xml
                        and candidate is not None
                        and len(set(candidate.filer_ciks)) > 1
                    )
                    or route_accession(
                        candidate,
                        state=state,
                        submissions_form=form,
                        submissions_filing_date=filed,
                        price_below=settings.events.form4_xml_price_below,
                        zero_price_codes=settings.events.form4_zero_price_xml_codes,
                    ).route
                    is Route.XML
                ):
                    xml_expected += 1
        del loaded, quarter_bulk, xml_saved  # released before the next quarter is read
        _LOGGER.info(
            "Form 4 bulk planned %dq%d: %d accessions queued, %d skipped; %.1fs elapsed",
            quarter.year,
            quarter.number,
            len(chosen),
            sum(accession in skip for accession in chosen),
            time.monotonic() - started,
        )
    # Rule 4: an accession already rechecked against its quarter's current zip hash
    # (by an earlier run whose recheck elsewhere in the quarter failed) is not
    # fetched again; only the failed ones are.
    manifests = _form4_manifests(conn, settings, manifest_counts) if rechecks else []
    for quarter, due in list(rechecks.items()):
        label = f"{quarter.year}q{quarter.number}"
        done = rechecked_against(manifests, label, digests[quarter])
        rechecks[quarter] = [row for row in due if row[0] not in done]
        xml_expected -= len(due) - len(rechecks[quarter])
        if not rechecks[quarter]:
            del rechecks[quarter]
    first_pages = {cik for _accession, cik, _form, _filed in stamp_work}
    by_cik: dict[str, list[str]] = defaultdict(list)
    for accession, cik, _form, _filed in stamp_work:
        by_cik[cik].append(accession)
    missing_stamps = 0
    for cik, accessions in by_cik.items():
        cached = source._load_stamps(cik)  # read once per issuer, not once per accession
        missing_stamps += sum(accession not in cached for accession in accessions)
    plan = plan_requests(
        RequestCounts(
            submissions_first_pages=len(first_pages),
            anchor_headers=missing_stamps if settings.edgar.stamp_sgml_check else 0,
            xml_fetches=xml_expected,
            order_samples=samples,
        ),
        budget=settings.events.sec_forms_max_requests,
        already_spent=source.requests,
    )
    if plan.refused:
        return (
            0,
            f"Form 4 bulk: {len(selected)} selected; {plan.message()}; "
            f"sec_forms_budget_refused: 1; "
            f"sec_forms_bulk_multi_owner_stored: {sum(multi_owner_stored.values())}",
        )

    added = 0
    quarter_added: Counter[Quarter] = Counter()
    quarter_changed: Counter[Quarter] = Counter()
    written_stored: set[str] = set()

    held = {
        accession
        for table in ("sec_filing_events", "sec_form4_transactions")
        for (accession,) in conn.execute(f"SELECT DISTINCT accession FROM {table}").fetchall()
    }

    def entered(
        filing: SecFormFiling, row_source: str, quarter: Quarter, tally: SecFormWrite
    ) -> None:
        if provenance is not None:
            rows = _sec_form_rows(filing, ingested_at=now, source=row_source)
            outcome = _write_outcome(tally)
            provenance.record(
                filing.accession, row_source, quarter, outcome, rows if tally.added else {}
            )

    def write_xml(filing: SecFormFiling) -> SecFormWrite:
        nonlocal added
        if provenance is not None:
            provenance.xml_input(filing.accession)  # kept before parse, or refused
        tally = write_sec_form_accession(
            conn, filing, ingested_at=now, source=XML_SOURCE, stored=held
        )
        if filing.accession in stored:
            written_stored.add(filing.accession)
        added += tally.added
        quarter = quarter_of(filing.filed_date)
        quarter_added[quarter] += tally.added
        quarter_changed[quarter] += tally.changed
        entered(filing, XML_SOURCE, accession_quarters.get(filing.accession, quarter), tally)
        return tally

    def write_bulk(filing: SecFormFiling, quarter: Quarter) -> SecFormWrite:
        nonlocal added
        tally = write_sec_form_accession(
            conn, filing, ingested_at=now, source=BULK_SOURCE, stored=held
        )
        entered(filing, BULK_SOURCE, quarter, tally)
        if filing.accession in stored:
            written_stored.add(filing.accession)
        added += tally.added
        quarter_added[quarter] += tally.added
        quarter_changed[quarter] += tally.changed
        return tally

    def stamp(cik: str, accession: str, filed: date) -> tuple[datetime, str, date] | None:
        payload = source._fetch_submissions(cik, {accession}).records.get(accession)
        checked = source._sec_stamped(cik, accession, filed)
        if (
            payload is None
            or payload.filing_date is None
            or checked is None
            or checked.accepted_at is None
        ):
            return None
        return checked.accepted_at, payload.form, payload.filing_date

    def checked(quarter: Quarter) -> bool:
        return order_check_path(settings, quarter, digests[quarter]).exists()

    #: A dry run's passing order checks: the marker names it would write (#2757).
    would_remember: list[str] = []

    def remember(quarter: Quarter) -> None:
        marker = order_check_path(settings, quarter, digests[quarter])
        if _DRY_RUN.get():  # a dry run changes nothing on disk; it names the marker
            would_remember.append(marker.name)
            return
        edgar_raw.write_atomic(marker, b"passed")

    counts: Counter[str] = Counter(load_counts)
    counts["sec_forms_bulk_multi_owner_stored"] = sum(multi_owner_stored.values())
    remaining = 0
    # Each quarter's own unwritten count, for its run row (#2728); they sum to `remaining`.
    quarter_remaining: Counter[Quarter] = Counter()
    checked_digests = completed.copy()
    route_quarters = sorted(queued_by_quarter)
    counts.update(manifest_counts)
    recheck_wanted = {row[0] for rows in rechecks.values() for row in rows}
    prior = prior_xml_hashes(manifests, recheck_wanted)
    rechecked: set[str] = set()

    def recheck(quarter: Quarter, quarter_bulk: InsiderBulk | None) -> BulkRouteResult | None:
        """Recheck the quarter's held XML accessions after a zip change; a result
        only on a budget stop, which then stands in for the route's. A failed
        recheck counts in the quarter's `remaining`, so its row is `partial`."""
        nonlocal remaining
        if provenance is None:
            return None
        due = rechecks.get(quarter, [])
        for position, (accession, cik, _form, filed) in enumerate(due):
            try:
                if source.requests >= settings.events.sec_forms_max_requests:
                    raise RequestBudgetStopped
                filing = source.sec_form4_accession(cik, accession, filed)
            except RequestBudgetStopped:
                pending = sum(row[0] not in skip for row in queued_by_quarter[quarter])
                stop = Counter({"sec_forms_budget_stopped": 1})
                return BulkRouteResult(stop, source.requests, len(due) - position + pending)
            if filing is None:
                counts["sec_forms_xml_recheck_failed"] += 1
                quarter_remaining[quarter] += 1
                remaining += 1
                continue
            record = quarter_bulk.accessions.get(accession) if quarter_bulk is not None else None
            if comparable(record, cik, settings.events.form4_multi_owner_xml):
                assert record is not None
                found = rule5.record(accession, record.transactions, filing.transactions)
                if rule5.enforcing:  # a marker only: the held fact is never rewritten
                    label = f"{quarter.year}q{quarter.number}"
                    provenance.set_markers(
                        {accession}, marker_entries(accession, label, digests.get(quarter), found)
                    )
            verdict = recheck_verdict(prior.get(accession), provenance.xml_input(accession).sha256)
            counts[f"sec_forms_xml_recheck_{verdict}"] += 1
            if verdict == "same":
                provenance.record(accession, XML_SOURCE, quarter, "recheck_same", {})
            else:  # both bodies are kept; a differing row takes the changed-row refusal
                tally = write_xml(filing)
                if tally.changed:
                    counts["sec_forms_changed"] += 1
            rechecked.add(accession)
        return None

    for position, quarter in enumerate(route_quarters):
        rows = queued_by_quarter[quarter]
        quarter_bulk = None
        # A quarter whose every accession is skipped is not read again, unless a changed
        # zip rechecks held accessions: rule 5 compares them with the new zip's rows.
        needed = any(row[0] not in skip for row in rows) or quarter in rechecks
        if needed and quarter in published and quarter not in unreadable:
            reread, reread_digests, _counts, bad = load_bulk_quarters(
                {quarter}, settings=settings, client=source._client, revalidate=False
            )
            quarter_bulk = reread.get(quarter)
            if (
                quarter in bad
                or quarter_bulk is None
                or reread_digests.get(quarter) != digests[quarter]
            ):
                # The zip changed since the plan read it: fail closed for the quarter.
                counts["sec_forms_bulk_unreadable"] += 1
                unreadable.add(quarter)
                quarter_bulk = None
            del reread
        stopped = recheck(quarter, quarter_bulk) if quarter in rechecks else None
        result = stopped or run_form4_bulk_route(
            rows,
            quarters={quarter: quarter_bulk},
            stamp=stamp,
            xml=source.sec_form4_accession,
            write=write_xml,
            write_bulk=write_bulk,
            now=now,
            price_below=settings.events.form4_xml_price_below,
            zero_price_codes=tuple(settings.events.form4_zero_price_xml_codes),
            order_sample_size=settings.events.form4_bulk_order_sample,
            multi_owner_xml=settings.events.form4_multi_owner_xml,
            budget=settings.events.sec_forms_max_requests,
            request_count=lambda: source.requests,
            checked=checked,
            remember_check=remember,
            skip_accessions=frozenset(skip),
            blocked_quarters=frozenset(unreadable),
            source_counts_failures=True,
            accession_quarters=accession_quarters,
            rule5=rule5,
            xml_accessions=marked,
        )
        del quarter_bulk  # released before the next quarter is read
        counts.update(result.counts)
        remaining += result.remaining
        quarter_remaining[quarter] += result.remaining
        # A failed stored accession must be compared again on the next run. New
        # accession failures do not prevent the digest from advancing (#2688).
        routed_stored = {row[0] for row in rows if row[0] not in skip and row[0] in stored}
        if (
            not result.counts.get("sec_forms_budget_stopped")
            and not result.counts.get("sec_forms_bulk_order_mismatch")
            and quarter not in unreadable
            and routed_stored <= written_stored
            and all(row[0] in rechecked for row in rechecks.get(quarter, ()))
        ):
            digest = digests.get(quarter)
            if digest is not None:
                checked_digests[f"{quarter.year}q{quarter.number}"] = digest
        _LOGGER.info(
            "Form 4 bulk routed %dq%d: %d queued, %d added, %d remaining, "
            "%d requests; %.1fs elapsed",
            quarter.year,
            quarter.number,
            len(rows),
            quarter_added[quarter],
            result.remaining,
            source.requests,
            time.monotonic() - started,
        )
        if result.counts.get("sec_forms_budget_stopped"):
            for later in route_quarters[position + 1 :]:
                unreached = len({row for row in queued_by_quarter[later] if row[0] not in skip})
                unreached += len(rechecks.get(later, ()))
                quarter_remaining[later] += unreached
                remaining += unreached
            break
    if cross_route_disagree:
        counts["sec_forms_bulk_xml_disagree"] = cross_route_disagree
    if rule5.enforcing and provenance is not None:
        # An accession compared this run (route or recheck) leaves its disagreements as
        # unresolved markers, naming the quarter's checked zip; a recheck that agreed
        # already left its resolved marker.
        for accession, found in sorted(rule5.found.items()):
            quarter = accession_quarters[accession]
            label = f"{quarter.year}q{quarter.number}"
            provenance.set_markers(
                {accession}, marker_entries(accession, label, digests.get(quarter), found)
            )
        # A marked accession compared again this run that now agrees is resolved
        # (#2994); one never compared again keeps its carried marker.
        resolved = sorted((marked & rule5.compared) - rule5.found.keys())
        for accession in resolved:
            quarter = accession_quarters[accession]
            label = f"{quarter.year}q{quarter.number}"
            provenance.set_markers(
                {accession}, marker_entries(accession, label, digests.get(quarter), ())
            )
        if resolved:
            counts["sec_forms_compare_marker_resolved"] = len(resolved)
    if rule5.tally.outcome(rule5.declaration.threshold) is Outcome.AT_OR_ABOVE and rule5.enforcing:
        link = ""
        unresolved = 0
        if provenance is not None:
            digest = provenance.finish()  # the manifest keeps the offending markers
            unresolved = len(
                {m["accession"] for m in provenance.markers if m["status"] == "unresolved"}
            )
            link = "" if provenance.dry_run else f"{PROVENANCE_KEY}={digest}; "
        raise Form4CompareThresholdError(
            f"{link}{rule5.tally.message(rule5.declaration.threshold)}; "
            f"form4_compare_markers={unresolved}; offending accessions: {offending(rule5)}"
        )
    # The manifest is written and its digest fixed before any run row cites it.
    # A dry run's quarter rows (rolled back) name no digest: no manifest was written.
    provenance_digest = None if provenance is None else provenance.finish()
    if provenance is not None and provenance.dry_run:
        provenance_digest = None
    window_quarters: list[str] = []
    for quarter in sorted(filing_quarters):
        label = f"{quarter.year}q{quarter.number}"
        if window is not None:
            window_quarters.append(
                f"{label} selected={len(queued_by_quarter.get(quarter, ()))} "
                f"rows_added={quarter_added[quarter]} remaining={quarter_remaining[quarter]}"
            )
            continue
        selected_count = len(queued_by_quarter.get(quarter, ()))
        digest = digests.get(quarter, "none")
        # `remaining` is this quarter's own count and sets its status; `run_remaining`
        # is the whole run's (#2728). `_bulk_run_fields` reads the digests back.
        # The digests lead in a pinned order (T348), so `checked_sha256` and
        # `provenance_sha256` survive a short `ingest.max_message_chars` cut.
        run_message = _clean(
            quarter_message(
                checked=checked_digests.get(label, "none"),
                provenance=provenance_digest,
                zip_sha256=digest,
                rest=(
                    f"quarter={label}; selected={selected_count}; "
                    f"rows_added={quarter_added[quarter]}; "
                    f"rows_changed={quarter_changed[quarter]}; "
                    f"remaining={quarter_remaining[quarter]}; run_remaining={remaining}; "
                    f"sec_forms_bulk_multi_owner_stored={multi_owner_stored[quarter]}"
                ),
            ),
            settings,
        )
        complete = quarter_remaining[quarter] == 0 and quarter not in unreadable
        _write_run(
            conn,
            uuid.uuid4().hex,
            now,
            now,
            SourceRun(
                "sec_insider_bulk",
                "ok" if complete else "partial",
                quarter_added[quarter],
                label,
                run_message,
            ),
            mode="backfill",
        )
    figures = ", ".join(f"{name}: {count}" for name, count in sorted(counts.items()))
    would_write = "".join(f"; order_check_would_write: {name}" for name in would_remember)
    markers = len(
        {
            m["accession"]
            for m in (provenance.markers if provenance else [])
            if m["status"] == "unresolved"
        }
    )
    compare = f"{rule5.tally.message(rule5.declaration.threshold)}; form4_compare_markers={markers}"
    scope = "" if window is None else f"window {window.label()} ({', '.join(window_quarters)}): "
    return added, (
        f"Form 4 bulk: {scope}{len(selected)} selected, {added} rows added, "
        f"{source.requests} requests, {remaining} remaining; {plan.message()}; {compare}; "
        f"{figures}{would_write}"
    )


def _write_sec_forms(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    raw_source: FilingSource,
    filings_13d: Callable[[], Sequence[SecFormFiling]],
    subjects: frozenset[str],
    now: datetime,
    *,
    form4: bool,
    form4_subjects: frozenset[str] | None = None,
    provenance: _Form4Provenance | None = None,
    window: FilingWindow | None = None,
) -> tuple[int, str]:
    """The SEC ownership forms step: the Form 4 bulk backfill when `form4` is set
    (an EDGAR backfill, or the current window's Form 4 filings when `window` is
    given, #4096) and the 13D filings `filings_13d` returns, each written for
    its subject CIKs in `subjects`. Form 4 uses `form4_subjects` when supplied.
    Returns the rows added and the run-message clause.
    The EDGAR chunk and `ingest_sec_forms` (#2624) both write through it.
    `provenance` is the writer run's Form 4 recorder (T348; `None` with the raw
    archive off); its manifest is written here even when the step stops early."""
    from tradepartner.adapters.edgar_source import EdgarFilingSource

    sec_added = sec_changed = sec_future = 0
    form4_message = ""
    _carry_markers(conn, settings, provenance, Counter())
    if (
        form4
        and isinstance(raw_source, EdgarFilingSource)
        and any(form in settings.events.sec_forms for form in ("4", "4/A"))
    ):
        try:
            with request_budget(
                raw_source._client,
                lambda: raw_source.requests,
                settings.events.sec_forms_max_requests,
            ):
                form4_added, form4_message = _write_form4_bulk(
                    conn,
                    settings,
                    raw_source,
                    form4_subjects if form4_subjects is not None else subjects,
                    now,
                    provenance=provenance,
                    window=window,
                )
        except RequestBudgetStopped:
            form4_added = 0
            form4_message = (
                f"Form 4 bulk: {raw_source.requests} requests; sec_forms_budget_stopped: 1"
            )
        sec_added += form4_added
    if provenance is not None:
        provenance.finish()
    for filing in filings_13d():
        for subject in filing.subject_ciks:
            if subject not in subjects:
                continue
            sec_write = write_sec_form_accession(
                conn, replace(filing, subject_ciks=(subject,)), ingested_at=now
            )
            sec_added += sec_write.added
            sec_changed += sec_write.changed
            sec_future += sec_write.not_yet_known
    source_counts = getattr(raw_source, "sec_forms_counts", {})
    figures = {"added": sec_added, "changed": sec_changed, "not_yet_known": sec_future}
    for name, count in source_counts.items():
        figures[name] = figures.get(name, 0) + count
    for name, count in getattr(raw_source, "sec_forms_requests", {}).items():
        figures[f"requests_{name}"] = count
    message = "; " + ", ".join(f"sec_forms_{name}: {count}" for name, count in figures.items())
    if form4_message:
        message += f"; {form4_message}"
    return sec_added, message


#: The run-row source of `ingest_sec_forms` (#2624); its quarters keep their
#: own `sec_insider_bulk` rows, as in the EDGAR chunk.
SEC_FORMS_SOURCE = "sec_forms"
#: The run-row sources of the SEC forms backfill: they say nothing about when
#: the bars or the master arrived, so freshness reads skip them (#2624).
SEC_FORMS_BACKFILL_SOURCES = frozenset({SEC_FORMS_SOURCE, "sec_insider_bulk"})
_SEC_13D_FORMS = frozenset({"SC 13D", "SC 13D/A", "SCHEDULE 13D", "SCHEDULE 13D/A"})


def _with_sec_forms_lock(
    settings: Settings,
    cursor: str,
    work: Callable[[], SourceRun],
    *,
    now: datetime | None = None,
    clock: Callable[[], datetime] = utc_now,
    mode: str = MODE,
    dry_run: bool = False,
    lock: str = "sec_forms",
) -> SourceRun:
    """Hold a process-wide SEC forms lock through fetch, write and failure recording.
    `lock` names it: `sec_forms` for the history (`--sec-forms-only`, a backfill's
    13D scan), `sec_forms_current` for the current step (#4096), so the current
    filings never wait for, or are skipped behind, a historical run."""
    path = Path(f"{settings.store.path}.{lock}.lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        message = _with_frames(f"{type(exc).__name__}: {exc}", exc, settings)
        run = SourceRun(SEC_FORMS_SOURCE, FAILED, 0, cursor, _clean(message, settings))
        return (
            run
            if dry_run
            else _record_only(settings, uuid.uuid4().hex, now or clock(), clock, run, mode)
        )
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            # Another runner holds the lease: record `skipped`, never `ok`, so
            # health can see the night's SEC forms did not run (#4058).
            run = SourceRun(SEC_FORMS_SOURCE, SKIPPED, 0, cursor, "sec_forms skipped: lock held")
            return (
                run
                if dry_run
                else _record_only(settings, uuid.uuid4().hex, now or clock(), clock, run, mode)
            )
        return work()
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _ingest_13d_chunk(
    settings: Settings,
    filings: FilingSource,
    now: datetime,
    clock: Callable[[], datetime],
    cursor: str,
    *,
    dry_run: bool,
    edgar_ok: bool = True,
    fenced: frozenset[str],
    window: FilingWindow | None = None,
) -> SourceRun:
    """Fetch and write SEC forms rows after the other chunks have finished. CIKs
    the EDGAR chunk fenced (#3550) get no rows, as before the move.

    With `window` (the nightly and the catch-up, #4096) this is the current step:
    the 13D filings and the Form 4 filings filed inside the window, under the
    `sec_forms_current` lock, so it never waits for the history. Without it (a
    backfill) it is the 13D history from `events.sec_forms_backfill_start`, as
    before; the backfill's EDGAR chunk writes that run's Form 4 rows itself.
    Each call refreshes the `sec_forms` heartbeat (#4074)."""
    held: list[SecFormFiling] = []
    raw = _unwrap(filings)
    begin = getattr(raw, "begin_sec_forms_chunk", None)
    sec_check = edgar_ok or callable(begin)
    label = "history" if window is None else f"window {window.label()}"
    progress = Progress(SEC_FORMS_SOURCE, settings)

    def prepare() -> None:
        if callable(begin):
            begin()
        with open_read_only(settings, retry=True) as conn:
            subjects = priced_ciks(conn) - fenced
        if _SEC_13D_FORMS & frozenset(settings.events.sec_forms):
            progress.phase(f"13d {label}")
            held.extend(
                raw.sec_forms_13d(subjects)
                if window is None
                else raw.sec_forms_13d(subjects, window.bounds())
            )
        validation = getattr(raw, "validation_failures", None)
        if validation is not None:  # the input-validation gate (#578), as `ingest_sec_forms`
            counted = {label: getattr(raw, name, 0) for name, label in _EMPTY_COUNTS}
            validation.raise_if_any(settings, counted)
        if sec_check:
            _check_source_failures(raw, dry_run=dry_run, fence=False)

    def write(conn: duckdb.DuckDBPyConnection, run_id: str) -> tuple[int, str]:
        subjects = priced_ciks(conn) - fenced
        written_at = ensure_tz_aware_utc(clock(), field_name="clock()")
        if window is None:
            added, message = _write_sec_forms(
                conn, settings, raw, lambda: held, subjects, written_at, form4=False
            )
            return added, f"{len(subjects)} subjects{message}"
        progress.phase(f"write {label}")
        # Form 4 keeps every stored security CIK, as `ingest_sec_forms` (#2624).
        form4_subjects = security_ciks(conn) - fenced
        provenance = _Form4Provenance.start(
            settings, run_id=run_id, writer=SEC_FORMS_SOURCE, mode=MODE
        )
        added, message = _write_sec_forms(
            conn,
            settings,
            raw,
            lambda: held,
            subjects,
            written_at,
            form4=True,
            form4_subjects=form4_subjects,
            provenance=provenance,
            window=window,
        )
        # A quarter index the Form 4 walk could not parse fails the chunk, as in
        # `ingest_sec_forms`: never an `ok` row over a skipped quarter.
        validation = getattr(raw, "validation_failures", None)
        if validation is not None:
            counted = {label: getattr(raw, name, 0) for name, label in _EMPTY_COUNTS}
            validation.raise_if_any(settings, counted)
        return added, (
            f"{len(subjects)} subjects; window={window.label()}"
            f"{_provenance_clause(provenance)}{message}"
        )

    def run() -> SourceRun:
        previous = getattr(raw, "sec_forms_tick", None)
        with progress:
            if hasattr(raw, "sec_forms_tick"):
                raw.sec_forms_tick = progress.tick
            try:
                result = _run_source(
                    SEC_FORMS_SOURCE,
                    write,
                    settings,
                    now,
                    clock,
                    cursor,
                    dry_run,
                    prepare=prepare,
                    after_commit=getattr(raw, "record_failures", None) if sec_check else None,
                )
            finally:
                if hasattr(raw, "sec_forms_tick"):
                    raw.sec_forms_tick = previous
            if result.status != OK:
                progress.fail()
            return result

    return _with_sec_forms_lock(
        settings,
        cursor,
        run,
        now=now,
        clock=clock,
        dry_run=dry_run,
        lock="sec_forms" if window is None else "sec_forms_current",
    )


def ingest_sec_forms(
    settings: Settings,
    filings: EdgarFilingSource,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> IngestResult:
    """The SEC ownership forms backfill alone (#2624, `ingest --source edgar
    --sec-forms-only`): the EDGAR backfill's SEC forms step with no filing index
    since 1993, master build, facts or events. It reads only the quarterly index
    rows from `events.sec_forms_backfill_start` and writes the Form 4 and 13D rows
    and run rows the EDGAR chunk's step writes (`_write_sec_forms`). 13D uses
    subject CIKs with stored daily prices; Form 4 keeps all stored security CIKs.
    A CIK the day's master build would add is not a 13D subject until prices
    are stored for it. One run row, source
    `sec_forms`, mode `backfill`; no other table is written."""
    if not settings.events.sec_forms_enabled:
        raise ValueError("ingest_sec_forms needs events.sec_forms_enabled")
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    held: list[SecFormFiling] = []

    def gate() -> None:
        validation = getattr(filings, "validation_failures", None)
        if validation is not None:
            counted = {label: getattr(filings, name, 0) for name, label in _EMPTY_COUNTS}
            validation.raise_if_any(settings, counted)

    def prepare() -> None:
        # The 13D fetches, with no store connection open, as `_prefetch` makes them.
        with open_read_only(settings, retry=True) as conn:
            subjects = priced_ciks(conn)
        if _SEC_13D_FORMS & frozenset(settings.events.sec_forms):
            held.extend(filings.sec_forms_13d(subjects))
        gate()
        _check_source_failures(filings, dry_run=False, fence=False)

    def work(conn: duckdb.DuckDBPyConnection, run_id: str) -> tuple[int, str]:
        subjects = priced_ciks(conn)
        form4_subjects = security_ciks(conn)
        provenance = _Form4Provenance.start(
            settings, run_id=run_id, writer=SEC_FORMS_SOURCE, mode="backfill"
        )
        added, message = _write_sec_forms(
            conn,
            settings,
            filings,
            lambda: held,
            subjects,
            now,
            form4=True,
            form4_subjects=form4_subjects,
            provenance=provenance,
        )
        gate()  # a quarter index the Form 4 walk could not parse fails the run
        # The manifest digest leads, before any text `max_message_chars` can cut (T348).
        return added, f"{len(subjects)} subjects{_provenance_clause(provenance)}{message}"

    cursor = f"since={settings.events.sec_forms_backfill_start.isoformat()}"
    run = _with_sec_forms_lock(
        settings,
        cursor,
        lambda: _run_source(
            SEC_FORMS_SOURCE,
            work,
            settings,
            now,
            clock,
            cursor,
            dry_run=False,
            mode="backfill",
            prepare=prepare,
            after_commit=getattr(filings, "record_failures", None),
        ),
        now=now,
        clock=clock,
        mode="backfill",
    )
    return IngestResult((run,))


#: The returned (never stored) status of a catch-up that stopped to yield the
#: store (#4096); it is not `ok`, so the command exits 1 and is rerun to resume.
PAUSED = "paused"


def ingest_sec_forms_current(
    settings: Settings,
    filings: FilingSource,
    *,
    since: date,
    until: date | None = None,
    clock: Callable[[], datetime] = utc_now,
    waiters: Callable[[Settings], Collection[int]] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> IngestResult:
    """The bounded catch-up of the current SEC forms (#4096, `ingest --source edgar
    --sec-forms-since`): the nightly's current step (`_ingest_13d_chunk` with a
    window) for one New York filing day at a time, from `since` to `until`
    (default: today), each day its own committed chunk and `sec_forms` run row
    (cursor `window=<day>`). It never reads the history: `since` may be at most
    `events.sec_forms_catchup_max_days` days back, and never before
    `events.sec_forms_backfill_start`.

    Before each day it yields the store (`ingest_maintain.yield_reason`): with a
    live waiter, or a quiet interval (the nightly's) open now or within the
    longest day so far (at least `events.sec_forms_catchup_horizon_seconds`), it
    stops with a `paused` result. Filings already stored are skipped, so a rerun
    resumes where it stopped. A failed day does not stop the later days; a day
    skipped (the current lock held) or locked stops the run."""
    from tradepartner.ingest_maintain import yield_reason
    from tradepartner.store.db import live_waiters

    if not settings.events.sec_forms_enabled:
        raise ValueError("ingest_sec_forms_current needs events.sec_forms_enabled")
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    today = _ny_date(now)
    last = today if until is None else min(until, today)
    if since > last:
        raise ValueError(f"--sec-forms-since {since.isoformat()} is after {last.isoformat()}")
    if since < settings.events.sec_forms_backfill_start:
        raise ValueError(
            f"--sec-forms-since {since.isoformat()} is before events.sec_forms_backfill_start; "
            "the history is --sec-forms-only's"
        )
    span = (today - since).days
    if span > settings.events.sec_forms_catchup_max_days:
        raise ValueError(
            f"--sec-forms-since {since.isoformat()} is {span} days back, over "
            f"events.sec_forms_catchup_max_days ({settings.events.sec_forms_catchup_max_days}); "
            "the history is --sec-forms-only's"
        )
    read_waiters = live_waiters if waiters is None else waiters
    horizon = settings.events.sec_forms_catchup_horizon_seconds
    runs: list[SourceRun] = []
    day = since
    while day <= last:
        cursor = f"window={day.isoformat()}"
        at = ensure_tz_aware_utc(clock(), field_name="clock()")
        reason = yield_reason(at, settings, read_waiters(settings), horizon)
        if reason is not None:
            runs.append(
                SourceRun(
                    SEC_FORMS_SOURCE,
                    PAUSED,
                    0,
                    cursor,
                    f"sec_forms catch-up paused before {day.isoformat()} ({reason}); "
                    "rerun to resume",
                )
            )
            break
        started = monotonic()
        run = _ingest_13d_chunk(
            settings,
            filings,
            at,
            clock,
            cursor,
            dry_run=False,
            fenced=frozenset(),
            window=FilingWindow(day, day),
        )
        horizon = max(horizon, monotonic() - started)
        runs.append(run)
        if run.status in (LOCKED, SKIPPED):
            break
        day += timedelta(days=1)
    return IngestResult(tuple(runs))


def _ingest_filings(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    filings: FilingSource,
    clock: Callable[[], datetime],
    run_id: str,
    *,
    rebuild_statement_facts: bool = False,
    rebuild_filing_events: bool = False,
    rebuild_classifications: bool = False,
    restamp: Sequence[ManifestRow] | None = None,
    on_restamp: Callable[[RestampResult], None] | None = None,
    restamp_window_ok: WindowEarlierOk | None = None,
    touched_ciks: frozenset[str] | None = None,
) -> tuple[int, str]:
    """The EDGAR chunk: build the master, delistings, classifications and
    facts once more from the recorded answers, add what changes an as-of
    read, write the statement facts' first vintages while the switch is on
    (module docstring; `rebuild_statement_facts` deletes the table first),
    then record the stored master rows this build no longer derives
    under `run_id` (#859: `master_underived`, health's
    `underived_master_rows`; `master-retract` withdraws them), except the
    rows of an owner-kept successor (`master.keep_successors`, #922)."""
    recorded = _Recorded(filings)
    # The fetch pass, so `now` is read only after every source answer. When
    # `filings` is already a frozen fetch pass (`_prefetch`, as both callers
    # do) nothing is left to fetch and repeating its build would only
    # recompute it (#564). A caller that hands an unfrozen source still
    # meets the input-validation gate before any row is written (#578).
    if not (isinstance(filings, _Recorded) and filings.frozen):
        _fetch_and_gate(recorded, settings)
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    # Each run fetches only today's SEC ticker file. Stored sightings include
    # pending first observations, so a rename needs confirmation (#2295).
    earlier = stored_snapshot_history(conn, now)
    if touched_ciks is not None:
        earlier = tuple(
            entry
            for entry in earlier
            if entry.cik in touched_ciks or entry.ticker in settings.benchmarks
        )
    master, delistings, classes, facts, unmatched = _build_filings(
        recorded,
        settings,
        now,
        earlier_fetches=earlier,
        renames=stored_rename_changes(conn, now, touched_ciks),
    )
    record_snapshot_sightings(conn, recorded.companies_snapshot(), now, master.listings)
    # #3550: the CIKs of this run's failed filings, fenced by `_prefetch`: their
    # stored rows stay as stored and nothing new is written for them. Decided before
    # the repair below, so a restamp cannot move a fenced CIK's stamps either.
    fence_pass = filings if isinstance(filings, _Recorded) else recorded
    fenced = fence_pass.fenced
    restamped = ""
    if restamp is not None:
        if fenced:
            # A repair that skipped a fenced CIK would leave it on its old stamps and
            # the next run would write its rows beside them (#1382): refuse instead.
            raise ValueError(
                f"restamp refused: {len(fenced)} CIKs are fenced by failing filings "
                f"({'; '.join(fence_pass.fenced_reasons)}); repair on a night nothing is fenced"
            )
        # The moves are an ingest of their own, one tick before the day's
        # rows: at `now` itself a moved fact accession would be part of this
        # run's ingest (`facts_as_of`'s latest-ingest rule), so a revision of
        # it at `now` could not leave it, and `_refiled` refuses it as
        # back-dated (#2968).
        result = restamp_from_manifest(
            conn,
            restamp,
            ingested_at=now - _RESTAMP_TICK,
            delistings=recorded.delistings(),
            window_ok=restamp_window_ok,
        )
        restamped = result.message()
        if on_restamp is not None:
            on_restamp(result)
        refused_cik = {cik for cik in result.refused}
        skipped = result.refused_securities | {
            row["security_id"] for row in master.securities if row["cik"] in refused_cik
        }
    else:
        skipped = frozenset()
    if fenced:
        skipped = frozenset(skipped) | {
            row["security_id"] for row in master.securities if row["cik"] in fenced
        }
    rebuilt = ""
    unjudged_ciks = _unjudged_ciks(recorded).ciks
    if rebuild_classifications:
        deleted = _delete_classifications(conn, master, skipped, unjudged_ciks)
        rebuilt = f"; classifications_deleted: {deleted}"
    added = 0
    for table, rows in (
        ("securities", master.securities),
        ("listings", master.listings),
        ("delistings", delistings.delistings),
        ("classifications", classes.classifications),
        ("facts", facts),
    ):
        # A refused CIK's rows stay as stored: the repaired cache would add
        # rows at the new stamps beside them (#1382, an owner decision).
        kept = [row for row in rows if row["security_id"] not in skipped] if skipped else rows
        added += _add_rows(conn, table, kept, ingested_at=now, current=False)
    chains = ""
    if settings.master.chains:
        chain_tally = _write_chains(conn, master, now, unjudged=unjudged_ciks, skipped=skipped)
        added += chain_tally.inserted
        chains = chain_tally.message()
    candidates = _chain_candidate_clause(
        chain_candidates(_unwrap(filings), settings, master, delistings=delistings.delistings)
    )
    statements = ""
    if settings.edgar.statement_facts_enabled:
        tally = _write_statement_facts(
            conn, recorded, _issuer_ciks(master, fenced), now, rebuild=rebuild_statement_facts
        )
        added += tally.added
        statements = tally.message(_unwrap(filings))
    elif rebuild_statement_facts:
        raise ValueError(_REBUILD_NEEDS_SWITCH)
    events = ""
    if settings.edgar.filing_events_enabled:
        event_tally = _write_filing_events(
            conn,
            recorded,
            _issuer_ciks(master, fenced),
            now,
            frozenset(settings.edgar.event_forms),
            rebuild=rebuild_filing_events,
        )
        added += event_tally.added
        events = event_tally.message(_unwrap(filings))
    elif rebuild_filing_events:
        raise ValueError(_REBUILD_EVENTS_NEEDS_SWITCH)
    sec_forms = ""
    form4_provenance: _Form4Provenance | None = None
    if settings.events.sec_forms_enabled and _FORM4_BACKFILL.get():
        form4_provenance = _Form4Provenance.start(
            settings, run_id=run_id, writer="edgar", mode="backfill"
        )
        subjects = (
            frozenset(
                cik for (cik,) in conn.execute("SELECT DISTINCT cik FROM securities").fetchall()
            )
            - fenced
        )
        sec_added, sec_forms = _write_sec_forms(
            conn,
            settings,
            _unwrap(filings),
            lambda: (),
            subjects,
            now,
            form4=True,
            provenance=form4_provenance,
        )
        added += sec_added
    skip = _unjudged_ciks(recorded).ciks
    keep = frozenset(settings.master.keep_successors)  # owner-accepted (#922)
    derived = frozenset(row["security_id"] for row in master.securities)
    if touched_ciks is None:
        found, _ = split_kept(stored_underived(conn, master, now, skip), keep, derived)
    else:
        all_ciks = frozenset(
            cik for (cik,) in conn.execute("SELECT DISTINCT cik FROM securities").fetchall()
        )
        previous = underived_as_of(conn, now).iter_rows(named=True)
        recomputed = stored_underived(conn, master, now, skip | (all_ciks - touched_ciks))
        complete = carry_forward_underived(recomputed, previous, touched_ciks, skip)
        found, _ = split_kept(complete, keep, derived)
    record_underived(conn, run_id, now, found)
    message = (
        f"{len(master.securities)} securities{_provenance_clause(form4_provenance)}"
        f"{_fence_clause(fence_pass)}; "
        f"unmatched: {len(master.unmatched_snapshot)} "
        f"snapshot, {len(delistings.unmatched)} delistings, {len(unmatched)} facts"
        f"{statements}{events}{sec_forms}{rebuilt}{restamped}{_source_counts(filings)}"
        f"{_filename_counts(master, delistings, filings)}{chains}{candidates}"
        f"{_rename_clause(master)}; "
        f"missing benchmarks: {', '.join(master.missing_benchmarks) or 'none'}"
    )
    return added, message


def _fence_clause(recorded: _Recorded) -> str:
    """The #3550 clause of the EDGAR run row: `"; edgar_fenced: N ciks, M accessions
    (reasons)"`, empty when nothing was fenced. It sits right after the securities
    count, ahead of the long clauses, so `ingest.max_message_chars` cannot cut it."""
    if not recorded.fenced_reasons:
        return ""
    n = recorded.fenced_unmapped
    unmapped = f"; {n} unmapped accessions" if n else ""
    return (
        f"; edgar_fenced: {len(recorded.fenced)} ciks, {recorded.fenced_accessions} accessions "
        f"({'; '.join(recorded.fenced_reasons)}"
        f"{unmapped})"
    )


def _rename_clause(master: MasterBuild) -> str:
    """The #3057 name-change clause: refused changes by reason, empty when none."""
    if not master.rename_refusals:
        return ""
    reasons = Counter(refusal.reason for refusal in master.rename_refusals)
    return "; rename_refused: " + ", ".join(f"{why} {n}" for why, n in sorted(reasons.items()))


def _chain_candidate_clause(candidates: Sequence[ChainCandidate]) -> str:
    """The #821 chain-candidate clause of the EDGAR run row: the count and the
    successor ids, or `none`. Health reads it beside `chain_price_break`."""
    if not candidates:
        return "; chain_candidates: none"
    named = ", ".join(candidate.successor_id for candidate in candidates)
    return f"; chain_candidates: {len(candidates)}: {named}"


#: How many conflicting CIKs the run message names (#2929); the count is whole.
_FILENAME_CONFLICTS_SHOWN = 5


def _filename_counts(master: MasterBuild, delistings: Any, filings: FilingSource) -> str:
    """The #1597 verdict and Form 25 counts, omitted with the switch off."""
    if not master.filename_enabled:
        return ""
    counts = dict(master.filename_counts)
    for key in (
        "filename_10ks_read",
        "filename_confirmed",
        "filename_single_reading",
        "filename_renamed",
        "filename_refused_contradicted",
        "filename_refused_owner",
        "filename_refused_coregistrant",
        "filename_refused_symbol",
        "filename_no_instance",
        "filename_no_exchange",
        "filename_class_unread",
        "filename_form25_rows",
        "filename_conflicts",
    ):
        counts.setdefault(key, 0)
    # #1662: an exchange mismatch only — a Form 25 of a CIK with an earlier
    # `filing_name` row, none of that CIK's on the Form 25's exchange (a 12(b)
    # text read differently). One on a listed exchange that names another class
    # (a warrant) is no mismatch.
    # #2927: the `filing_name` rows grouped once, by CIK and by security,
    # so each Form 25 reads its own rows, not every listing row.
    named_by_cik: dict[str, list[Row]] = defaultdict(list)
    named_by_id: dict[str, list[Row]] = defaultdict(list)
    for listing in master.listings:
        if listing["provenance"] == "filing_name":
            named_by_cik[security_cik(listing["security_id"])].append(listing)
            named_by_id[listing["security_id"]].append(listing)
    counts["filename_form25_unmatched"] = sum(
        1
        for row in delistings.unmatched
        if any(listing["known_at"] <= row.accepted_at for listing in named_by_cik.get(row.cik, ()))
        and not any(
            listing["known_at"] <= row.accepted_at and listing["exchange"] == row.exchange
            for listing in named_by_cik.get(row.cik, ())
        )
    )
    counts["filename_transfers_delisted"] = sum(
        1
        for row in delistings.delistings
        if row["filed_at"].year < 2019
        and any(
            listing["exchange"] != row["exchange"] and listing["known_at"] > row["filed_at"]
            for listing in named_by_id.get(row["security_id"], ())
        )
    )
    source = _unwrap(filings)
    for key in ("filename_index_fetches", "filename_document_fetches"):
        counts[key] = int(getattr(source, key, 0))
    # #2941: the read 10-Ks whose filer FSN never names (its period unloaded
    # or failed, no cover cache): a co-registrant copy among them is not caught.
    counts["filename_entity_unknown"] = int(getattr(source, "filename_fsn_missing", 0))
    text = "".join(f"; {key}: {value}" for key, value in sorted(counts.items()))
    # #2929: the first few CIKs a class conflict failed closed, to look up.
    # #2932: CIKs whose filename fetch failed past the retries, failed closed.
    fetch_failed = tuple(getattr(source, "filename_fetch_failed_ciks", ()))
    if fetch_failed:
        shown = ", ".join(fetch_failed[:_FILENAME_CONFLICTS_SHOWN])
        more = len(fetch_failed) - _FILENAME_CONFLICTS_SHOWN
        text += f"; filename fetch incomplete: {len(fetch_failed)} ({shown}" + (
            f", +{more})" if more > 0 else ")"
        )
    conflicted = tuple(getattr(master, "filename_conflict_ciks", ()))
    if conflicted:
        shown = ", ".join(conflicted[:_FILENAME_CONFLICTS_SHOWN])
        more = len(conflicted) - _FILENAME_CONFLICTS_SHOWN
        text += f"; filename_conflict_ciks: {shown}" + (f" (+{more})" if more > 0 else "")
    return text


def _held_ids(conn: duckdb.DuckDBPyConnection, ids: Sequence[str]) -> frozenset[str]:
    """The ids among `ids` an open paper window holds (#821): the held gate
    now lives in `store.master`, beside the chain writer both paths share
    (#1838)."""
    return _master_held_ids(conn, ids)


def _delete_classifications(
    conn: duckdb.DuckDBPyConnection,
    master: MasterBuild,
    skipped: Container[str],
    unjudged: Container[str],
) -> int:
    """Delete the `classifications` rows of the securities the build derives,
    less those of a CIK it cannot rewrite whole: one a restamp refused
    (`skipped`) or one whose filings failed this run (`unjudged`, #859's
    hold). A stored security the build no longer derives (an owner-kept
    successor, #922) keeps its rows: nothing would write them back."""
    held = {
        row["cik"]
        for row in master.securities
        if row["security_id"] in skipped or row["cik"] in unjudged
    }
    ids = sorted({r["security_id"] for r in master.securities if r["cik"] not in held})
    if not ids:
        return 0
    deleted = conn.execute(
        "DELETE FROM classifications WHERE security_id IN (SELECT unnest(?))", [ids]
    ).fetchone()
    return int(deleted[0]) if deleted else 0


def _source_counts(filings: FilingSource) -> str:
    """`"; unstamped: N filings, M facts; skipped filers: K"`, naming only the
    attributes `filings` exposes, so rows the EDGAR adapter (T11b, T11c) left
    out stay visible in the run row (#172). Duck-typed: each attribute is a
    count or a collection; a fixture source has none and adds nothing.

    Read once, after both builds, from the unwrapped source. The contract
    this relies on: `unstamped_filings` and `skipped_filers` hold the result
    of the run's one `filing_index` call, and `unstamped_facts` accumulates
    over every `facts` call on the source instance, never reset per CIK.
    The counts sit before the variable-length benchmarks list so
    `ingest.max_message_chars` never cuts them off. `filings` arrives
    wrapped in `_Recorded` (T17's fetch pass), so the counts are read from
    the adapter underneath, never from the proxy (#194). The adapter must
    hold them as plain attributes set during the fetch pass, never as
    properties that fetch: this read runs after the pass is frozen, inside
    the write transaction."""
    filings = _unwrap(filings)

    def count(attribute: str) -> int | None:
        value = getattr(filings, attribute, None)
        return None if value is None else int(value if isinstance(value, int) else len(value))

    unstamped = [
        f"{n} {what}"
        for what in ("filings", "facts")
        if (n := count(f"unstamped_{what}")) is not None
    ]
    parts = [f"unstamped: {', '.join(unstamped)}"] if unstamped else []
    if (skipped := count("skipped_filers")) is not None:
        parts.append(f"skipped filers: {skipped}")
    for attribute, label in (
        ("fsn_reissued", "FSN re-issued"),  # T11c: re-issued or rolled-up periods
        ("fsn_duplicates", "FSN duplicates"),
        ("fsn_reissue_undetected", "FSN re-issues unchecked"),
        ("fsn_incomplete_listings", "FSN incomplete listings"),
        ("cover_incomplete_listings", "cover incomplete listings"),  # #612: per-document
        ("fsn_exchange_axis_mismatch", "FSN exchange-axis mismatches"),  # #1541
        ("cover_exchange_axis_mismatch", "cover exchange-axis mismatches"),
        ("fsn_missing", "FSN missing"),  # T11d: older cover-form accessions not in FSN
        ("pre_xml_delistings", "pre-XML delistings"),
        ("pre_floor_delistings", "pre-floor delistings"),  # #3814
        ("unread_html_delistings", "unread HTML delistings"),  # #3084
        ("unstamped_delistings", "unstamped delistings"),  # T11f
        ("failed_filings", "failed filings"),  # T11h: the failure policy
        ("quarantined", "quarantined"),
        ("facts_missing", "facts missing"),  # T11h: T11e's company-facts-404 leftover
        ("facts_bulk_empty", "empty bulk facts"),  # #566: `{}` companyfacts.zip members
        ("submissions_bulk_empty", "empty bulk submissions"),
        ("bulk_not_modified", "bulk zips kept (304)"),  # #2594: conditional GET hits
        ("facts_api_empty", "empty API facts"),  # #576: per-CIK API 200 `{}`
        ("submissions_api_empty", "empty API submissions"),
        ("stamp_check_mismatched_ciks", "CIKs stamped from SGML"),  # #1494
        ("stamps_from_sgml", "stamps from SGML"),
        ("stamps_reused", "stamps reused across CIKs"),  # #3911
        ("stamp_reuse_conflicts", "stamps refetched on a CIK conflict"),
        ("stamps_sgml_unread", "stamps unread in SGML"),
        ("stamps_api_fallback", "stamps from API fallback"),  # #1686
        ("stamp_fallback_ciks", "CIKs on API fallback"),
        ("stamps_sgml_overlong", "stamps with overlong SGML headers"),
        ("stamp_check_unread_ciks", "CIKs stamped unchecked"),
        ("facts_bulk_keyless", "keyless bulk facts"),  # #599: facts but no `cik`
        ("facts_api_keyless", "keyless API facts"),
        ("facts_capped_dropped", "capped facts dropped"),  # #610 X2
    ):
        if (n := count(attribute)) is not None:
            parts.append(f"{label}: {n}")
    return "".join(f"; {part}" for part in parts)


def _build_filings(
    filings: FilingSource,
    settings: Settings,
    ingested_at: datetime,
    *,
    fetch: bool = False,
    earlier_fetches: Sequence[CompanySnapshotEntry] = (),
    renames: Sequence[RenameChange] = (),
    progress: Progress | None = None,
) -> tuple[MasterBuild, Any, ClassificationBuild, tuple[Row, ...], tuple[FactRecord, ...]]:
    """The builds over `filings`, the master also over `earlier_fetches`
    (the store's snapshot rows as fetches, #2291). The fetch pass (`fetch`) also asks
    `statement_facts` for every issuer CIK while the switch is on (#660),
    after `facts`, so one payload read fills both caches; the records are
    dropped here and read again per CIK under the lock. It asks
    `filing_events` for every issuer CIK while that switch is on (#1358),
    the same way."""
    if progress is not None:  # build_master reads per CIK without ticks: a truthful label
        progress.phase("build master")
    master = build_master(
        filings,
        settings,
        ingested_at=ingested_at,
        earlier_fetches=earlier_fetches,
        renames=renames,
    )
    if progress is not None:
        progress.phase("build delistings")
    form25 = filings.delistings()
    delistings = build_delistings(
        form25,
        master,
        ingested_at=ingested_at,
        reregistrations=reregistrations_by_cik(
            _filing_index_for_forms(filings, REREGISTRATION_FORMS)
        ),
        transfer_window_sessions=settings.master.transfer_window_sessions,
    )
    registration_reader = getattr(filings, "transfer_registrations", None)
    if callable(registration_reader):
        # #4114: only a Form 25 that ended a class can move it to another exchange.
        resolved = resolved_filings(form25, delistings)
        transfer_rows = transfer_listing_rows(
            master,
            delistings,
            resolved,
            registration_reader(resolved) if resolved else [],
            ingested_at=ingested_at,
        )
        if transfer_rows:
            master = replace(master, listings=(*master.listings, *transfer_rows))
    if progress is not None:
        progress.phase("build classifications")
    classes = build_classifications(filings, master, settings, ingested_at=ingested_at)
    if settings.master.chains:  # #821: the chained rows, on the classification
        if progress is not None:
            progress.phase("build chains")
        types = {row["security_id"]: row["security_type"] for row in classes.classifications}
        chain_build = build_chains(filings, settings, master, types, ingested_at=ingested_at)
        master = replace(master, chains=chain_build.chains, chain_refusals=chain_build.refusals)
    ciks = _issuer_ciks(master)
    preload = getattr(_unwrap(filings), "preload_first_known", None)
    if preload is not None:  # one scan of the stored index, not one per CIK
        preload(ciks)
    per_tick = settings.progress.fetch_companies_per_tick
    records: list[FactRecord] = []
    if progress is not None:
        progress.phase("fetch companies")
    for number, cik in enumerate(ciks, 1):
        records.extend(filings.facts(cik, list(FACT_NAMES)))
        if progress is not None and number % per_tick == 0:
            progress.tick(number, len(ciks))
    if progress is not None:
        progress.tick(len(ciks), len(ciks))
    if fetch and settings.edgar.statement_facts_enabled:
        if progress is not None:
            progress.phase("fetch statement facts")
        for number, cik in enumerate(ciks, 1):
            filings.statement_facts(cik)
            if progress is not None and number % per_tick == 0:
                progress.tick(number, len(ciks))
        if progress is not None:
            progress.tick(len(ciks), len(ciks))
    if fetch and settings.edgar.filing_events_enabled:  # #1358: full history, every run
        if progress is not None:
            progress.phase("fetch filing events")
        for number, cik in enumerate(ciks, 1):
            filings.filing_events(cik)
            if progress is not None and number % per_tick == 0:
                progress.tick(number, len(ciks))
        if progress is not None:
            progress.tick(len(ciks), len(ciks))
    if progress is not None:
        progress.phase("build facts")
    link = settings.edgar.class_member_link
    facts, unmatched = fact_rows(
        records,
        master,
        classes,
        ingested_at=ingested_at,
        class_member_overrides=settings.edgar.class_member_overrides,
        class_member_link=link,
        dead_class_filings=settings.edgar.dead_class_filings,
        lettered_member_max_minor_share=settings.edgar.lettered_member_max_minor_share,
        cover_pages_at=_listing_pages(filings, master, ciks) if link else None,
    )
    return master, delistings, classes, facts, unmatched


def _listing_pages(
    filings: FilingSource, master: MasterBuild, ciks: Iterable[str]
) -> dict[str, list[datetime]]:
    """Per CIK, the acceptance of each cover page listing a class, at least
    the CIK's first issuer filing, as `build_master` dates a page
    (`MasterBuild.shown`): the pages rule 3 of the class-member link counts
    (T190d). The answers are those `build_master` already asked for."""
    first = {
        row["cik"]: row["known_at"]
        for row in master.securities
        if row["security_id"] == primary_security_id(row["cik"])
    }
    out: dict[str, list[datetime]] = {}
    for cik in ciks:
        floor = first.get(cik)
        out[cik] = sorted(
            max(page.accepted_at, floor) if floor is not None else page.accepted_at
            for page in filings.cover_pages(cik)
            if page.listings
        )
    return out


def _issuer_ciks(master: MasterBuild, fenced: Container[str] = frozenset()) -> list[str]:
    """The issuer CIKs the facts and statement facts are asked for, sorted,
    without the `fenced` ones (#3550)."""
    return sorted(
        {
            row["cik"]
            for row in master.securities
            if not row["benchmark"] and row["cik"] not in fenced
        }
    )


# --- The store restamp from a stamps-repair manifest (#1382, plan T166b) ---

#: The fact tables the restamp moves, in write order.
RESTAMP_TABLES: tuple[str, ...] = (
    "securities",
    "listings",
    "classifications",
    "facts",
    "delistings",
)

#: The tables the restamp moves by `(cik, accession)` instead of `security_id`
#: (T318b, #2703): a `filing_index` row has no security, and an accession can
#: have several revision rows that all move with it.
RESTAMP_ACCESSION_TABLES: tuple[str, ...] = ("filing_index",)

#: A manifest CIK as the store keeps it: ten digits, zero-padded.
_MANIFEST_CIK = re.compile(r"\d{10}")


def read_manifest(path: Path) -> list[ManifestRow]:
    """The rows of the stamps-repair manifest at `path` (a CSV with
    T166's `MANIFEST_COLUMNS` as its header), each parsed by
    `ManifestRow.from_record`. Raises `ValueError` on a missing
    column, a short row, a CIK that is not ten digits or a naive stamp,
    before anything is written."""
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        missing = [f for f in MANIFEST_COLUMNS if f not in (reader.fieldnames or ())]
        if missing:
            raise ValueError(f"{path}: manifest lacks column(s) {', '.join(missing)}")
        changes: list[ManifestRow] = []
        for line, record in enumerate(reader, start=2):
            if any(record.get(f) is None for f in MANIFEST_COLUMNS):
                raise ValueError(f"{path}:{line}: a row with too few fields")
            cik = record["cik"]
            if not _MANIFEST_CIK.fullmatch(cik):
                raise ValueError(f"{path}:{line}: cik must be 10 digits, got {cik!r}")
            changes.append(ManifestRow.from_record(record))
        return changes


class RestampAborted(ValueError):
    """A manifest change touches an open paper window: nothing is written
    (data-releases runbook, rule 5)."""


#: A stamps-repair manifest's file name: `v<PARSER_VERSION>.<release>.manifest.csv`.
_MANIFEST_NAME = re.compile(r"v(\d+)\.(.+)\.manifest\.csv")


def manifest_release(path: Path) -> str:
    """The release a stamps-repair manifest belongs to, read from its name
    (`v<PARSER_VERSION>.<release>.manifest.csv`, the cache driver's name).
    Raises `ValueError` for any other name or another parser version."""
    from tradepartner.adapters.edgar_source import PARSER_VERSION  # it imports this module

    match = _MANIFEST_NAME.fullmatch(path.name)
    if match is None or int(match.group(1)) != PARSER_VERSION:
        raise ValueError(
            f"{path.name}: a manifest named v{PARSER_VERSION}.<release>.manifest.csv "
            "is needed to read its release"
        )
    return match.group(2)


@dataclass(frozen=True)
class WindowEarlierOk:
    """The read-only pre-check file (T166f's `precheck.<release>.json`,
    read by `restamp_precheck.load_precheck`) that lets a restamp move
    in-window corrections (#1497 decision (d)), with the `release` of the
    manifest it is used with. `path` names the file in refusals."""

    path: Path
    release: str
    precheck: PrecheckFile

    @classmethod
    def read(cls, path: Path, *, release: str) -> WindowEarlierOk:
        """Load the pre-check file at `path` for the manifest's `release`.
        Raises `ValueError` on a missing or malformed field; whether the file
        allows the restamp is decided inside the restamp's transaction
        (`restamp_from_manifest`), not here."""
        try:
            precheck = load_precheck(path)
        except (KeyError, TypeError) as exc:
            raise ValueError(f"{path}: not a pre-check file ({exc!r})") from None
        return cls(path=path, release=release, precheck=precheck)

    def backup(self) -> str:
        """The stamps cache backup a stale-file refusal names (runbook)."""
        from tradepartner.adapters.edgar_source import PARSER_VERSION  # it imports this module

        return f"stamps/v{PARSER_VERSION}.{self.release}.bak"


def _window_ok_refusal(
    conn: duckdb.DuckDBPyConnection, ok: WindowEarlierOk, first: date | None
) -> str | None:
    """Why the pre-check file `ok` cannot let this restamp move in-window
    corrections, or None when it can: it must say pass, for this manifest's
    release and the store's window start, and the instants and the journal
    high-water mark T166f's query recomputes now must equal the file's."""
    name, file = ok.path.name, ok.precheck
    if not file.passed:
        return f"pre-check {name} does not say pass"
    if file.release != ok.release:
        return f"pre-check {name} is for release {file.release}, the manifest's is {ok.release}"
    if file.window_first_session != first:
        return (
            f"pre-check {name} is for window start {file.window_first_session}, "
            f"the store's is {first}"
        )
    if tuple(read_instants(conn)) != tuple(sorted(set(file.instants))) or (
        journal_high_water(conn) != file.journal_high_water
    ):
        return (
            f"pre-check {name} is stale: the store's read instants or journal high-water mark "
            f"changed since it was made; restore the stamps cache from {ok.backup()}, "
            "close the release as rolled back and start a new one with a fresh pre-check"
        )
    return None


@dataclass(frozen=True)
class RestampResult:
    """What one restamp did: `moved` rows per table, the CIKs it `refused`
    (security CIK -> why; none of their rows moved, an owner decision on
    #1382), the number of manifest rows that change a stamp, and the stored
    `security_id`s of the refused CIKs (the run writes none of their rows)."""

    moved: Mapping[str, int]
    refused: Mapping[str, str]
    changes: int
    refused_securities: frozenset[str] = frozenset()

    def message(self) -> str:
        """The run message's restamp part."""
        moved = ", ".join(
            f"{t} {self.moved.get(t, 0)}"
            for t in (*RESTAMP_TABLES, "delisting_reasons", *RESTAMP_ACCESSION_TABLES)
        )
        refused = ", ".join(f"{cik} ({why})" for cik, why in sorted(self.refused.items()))
        return (
            f"; restamp: {self.changes} changes, moved {moved}; "
            f"refused {len(self.refused)} CIKs{': ' + refused if refused else ''}"
        )


def _ny_date(instant: datetime) -> date:
    return instant.astimezone(_NEW_YORK).date()


#: How far before the run's instant `_ingest_filings` stamps a restamp's
#: moves (`ingested_at`), so the day's writes and revisions are a later
#: ingest of every moved accession (#2968).
_RESTAMP_TICK = timedelta(microseconds=1)

#: The rows a restamp may move in every table: EDGAR-sourced, `filing`
#: provenance, never a row stamped at its own ingest (a revision or a
#: retraction stamped at `ingested_at`).
_RESTAMPABLE = "t.source = 'edgar' AND t.provenance = 'filing' AND t.known_at <> t.ingested_at"


def _earlier_ok(change: ManifestRow, first: date, instants: Sequence[datetime]) -> bool:
    """True when the in-window `change` may move under a passing pre-check:
    T166f's rule allows it and no read instant `t` has `new <= t < old` (no
    paper decision read the row before the correction that reads it
    differently after)."""
    return in_window_change_allowed(change, first) and not crossed_instants(
        change.old_stamp, change.new_stamp, instants
    )


def _crosses(change: ManifestRow, instants: Sequence[datetime]) -> bool:
    """True when a read instant `t` lies between the change's stamps, in
    either direction (`new <= t < old` or `old <= t < new`): a paper decision
    at `t` would read the row differently after the move. A row dated before
    the window's first session can still cross one (`close(S-1)`, a window's
    `started_at`), so this is checked for every changed row (#1522)."""
    return bool(
        crossed_instants(change.old_stamp, change.new_stamp, instants)
        or crossed_instants(change.new_stamp, change.old_stamp, instants)
    )


def restamp_from_manifest(
    conn: duckdb.DuckDBPyConnection,
    changes: Sequence[ManifestRow],
    *,
    ingested_at: datetime,
    delistings: Iterable[DelistingFiling],
    window_ok: WindowEarlierOk | None = None,
) -> RestampResult:
    """Move the stored stamps the manifest `changes` repair, inside the
    caller's transaction; never a delete and re-insert.

    **One matching rule.** A row moves with a change (stamps-file CIK `C`,
    accession `A`, old -> new) when its `known_at` is the old stamp and it
    belongs to a CIK whose rows `A`'s stamp is written on: `C` itself (a
    company's own filings stamp its own `securities`, `listings`,
    `classifications` and `facts` rows), and, when `A` is a Form 25 or
    25-NSE in `delistings` (the source's records), that filing's subject
    company, whose relisting or successor rows can carry the Form 25's stamp
    (master's `_event`) though the stamp is read from the exchange's stamps
    file. A `delistings` row moves only with its own accession: the subject,
    form, class title and exchange of `A`'s record, and `filed_at` equal to
    the old stamp. Only EDGAR `filing` rows not stamped at their own
    `ingested_at` move (`_RESTAMPABLE`); retractions and snapshot rows never
    do. A moved row gets the new stamp as `known_at` (and as `filed_at`, a
    delisting's stamp) and `ingested_at` as its `ingested_at`; nothing else
    changes. A moved `facts` row with a later stored ingest of its accession (or a revision at
    its own) keeps its `ingested_at` (#2970), so a restamp never changes a read after it.

    Every reason revision keyed to a moved delisting follows its `filed_at` to
    the new stamp. A Form 25 reason known at the old stamp moves to the new
    stamp; independent evidence keeps its acceptance time, and an as-of read
    cannot attach it before the corrected filing.
    A move is refused when independent evidence falls between the old and
    corrected filing times, since its classification would need a rebuild.

    **`filing_index`** (T318b, #2703) has its own match path, on
    `(cik, accession)` with `accepted_at` equal to the old stamp (EDGAR
    `filing` rows only). It moves every revision of a matched accession: the
    earliest row (`known_at = accepted_at`) takes the new stamp as both, later
    rows take it as `accepted_at` and keep their `known_at`; every moved row
    gets `ingested_at`. An accession whose new stamp is at or after one of
    its revisions' `known_at`, or that two changes move to different new
    stamps, is refused: its subject CIK (the filer's, or a Form 25's
    subject) lands in `refused` naming the accession, and none of that CIK's
    rows move. A Form 25's filer is not refused: its other accessions move.

    **Refused CIKs**, by the matched rows' security CIK (none of the CIK's
    rows move; listed in the result): a change moving a date a column was
    derived from (a matched `listings` row when the acceptance's session
    moves, as `valid_from` is that session; a successor `securities` id
    `<cik>@<session>` likewise; a matched `facts` row whose `as_of_date` is
    the old New York date, the cap, when that date moves; a matched
    `delistings` row whose `effective_on` is the old date plus the Rule
    12d2-2 default); one row matched by two different new stamps; a moved
    row landing on a row already stored at the new stamp.

    **Aborts** with `RestampAborted`, before any write, when any change's old
    or new stamp falls on or after the first session of an open paper
    window (`window_first_session`). With `window_ok` (#1497 decision (d),
    T166e) an in-window change may move, but only when the pre-check file
    passes for this release and window start and still matches the store
    (`_window_ok_refusal`, else `RestampAborted` naming the cache backup),
    when T166f's `in_window_change_allowed` allows it (an `sgml` move earlier
    by at most New York's offset); any other in-window change aborts as
    without it. Whenever a window is open, with or without `window_ok`, any
    changed row, in or before the window, whose move crosses one of the
    store's read instants (`restamp_precheck.read_instants`) aborts the run
    (`_crosses`, both directions; #1522: a row dated S-1 can cross
    `close(S-1)`).
    The refusals below apply to the in-window changes as to any. After the writes, a changed set of
    `security_id`s in any table raises `RuntimeError`, so the caller's
    transaction rolls back (the restamp never mints an id)."""
    ingested_at = ensure_tz_aware_utc(ingested_at, field_name="ingested_at")
    moving = [c for c in changes if c.changed]
    first = window_first_session(conn)
    if window_ok is not None:
        why = _window_ok_refusal(conn, window_ok, first)
        if why is not None:
            raise RestampAborted(why)
    if first is not None:
        instants = read_instants(conn)
        crossing = [c for c in moving if _crosses(c, instants)]
        if crossing:
            listed = "; ".join(
                f"{c.cik} {c.accession} {c.old_stamp.isoformat()} -> {c.new_stamp.isoformat()}"
                for c in crossing
            )
            raise RestampAborted(
                f"{len(crossing)} manifest change(s) cross a read instant of the open paper "
                f"window (first session {first.isoformat()}): {listed}"
            )
        inside = [
            c for c in moving if _ny_date(c.old_stamp) >= first or _ny_date(c.new_stamp) >= first
        ]
        if window_ok is not None:
            inside = [c for c in inside if not _earlier_ok(c, first, window_ok.precheck.instants)]
        if inside:
            listed = "; ".join(
                f"{c.cik} {c.accession} {c.old_stamp.isoformat()} -> {c.new_stamp.isoformat()}"
                for c in inside
            )
            raise RestampAborted(
                f"{len(inside)} manifest change(s) at or after the open paper window's "
                f"first session {first.isoformat()}: {listed}"
            )
    for change in moving:
        if change.new_stamp > ingested_at:
            raise ValueError(
                f"{change.accession}: new stamp {change.new_stamp.isoformat()} is after "
                f"ingested_at {ingested_at.isoformat()}"
            )

    # Per change, the CIKs whose rows its accession stamped: the stamps-file
    # CIK, and for a Form 25 or 25-NSE also its subject (a relisting or a
    # successor's rows can carry the Form 25's stamp, master's `_event`).
    filed = {d.accession: d for d in delistings}
    cik_map: set[tuple[str, datetime, datetime, bool, bool, date]] = set()
    delisting_map: set[tuple[str, str, str, str, datetime, datetime, bool, date]] = set()
    for c in moving:
        flags = (
            _ny_date(c.old_stamp) != _ny_date(c.new_stamp),
            session_of(c.old_stamp) != session_of(c.new_stamp),
            _ny_date(c.old_stamp),
        )
        cik_map.add((c.cik, c.old_stamp, c.new_stamp, *flags))
        if (d := filed.get(c.accession)) is not None:
            cik_map.add((d.cik, c.old_stamp, c.new_stamp, *flags))
            delisting_map.add(
                (
                    d.cik,
                    d.form,
                    d.class_title,
                    d.exchange,
                    c.old_stamp,
                    c.new_stamp,
                    flags[0],
                    flags[2],
                )
            )
    for temp in _RESTAMP_TEMPS:
        conn.execute(f"DROP TABLE IF EXISTS {temp}")
    conn.execute(
        "CREATE TEMP TABLE _restamp_cik (cik VARCHAR, old TIMESTAMPTZ, new TIMESTAMPTZ, "
        "date_moves BOOLEAN, session_moves BOOLEAN, old_day DATE)"
    )
    conn.execute(
        "CREATE TEMP TABLE _restamp_delisting (subject VARCHAR, form VARCHAR, "
        "class_title VARCHAR, exchange VARCHAR, old TIMESTAMPTZ, new TIMESTAMPTZ, "
        "date_moves BOOLEAN, old_day DATE)"
    )
    conn.execute(
        "CREATE TEMP TABLE _restamp_sids AS SELECT DISTINCT security_id, cik FROM securities"
    )
    conn.execute("CREATE TEMP TABLE _restamp_refused (cik VARCHAR)")
    if cik_map:
        conn.executemany("INSERT INTO _restamp_cik VALUES (?, ?, ?, ?, ?, ?)", sorted(cik_map))
    if delisting_map:
        conn.executemany(
            "INSERT INTO _restamp_delisting VALUES (?, ?, ?, ?, ?, ?, ?, ?)", sorted(delisting_map)
        )
    # Each table's matched rows over `t`, with the row's security CIK `s.cik`
    # and its change `m`; a refused CIK's rows never match.
    keep = "s.cik NOT IN (SELECT cik FROM _restamp_refused)"
    matched: dict[str, str] = {
        table: (
            f"FROM {table} t JOIN _restamp_sids s ON s.security_id = t.security_id "
            "JOIN _restamp_cik m ON m.cik = s.cik AND m.old = t.known_at "
            f"WHERE {_RESTAMPABLE} AND {keep}"
            + (
                " AND NOT coalesce(t.retracted, FALSE)"
                if table in ("securities", "listings")
                else ""
            )
        )
        for table in RESTAMP_TABLES
        if table != "delistings"
    }
    matched["delistings"] = (
        "FROM delistings t JOIN _restamp_sids s ON s.security_id = t.security_id "
        "JOIN _restamp_delisting m ON m.subject = s.cik AND m.form = t.form "
        "AND m.class_title = t.class_title AND m.exchange = t.exchange "
        f"AND m.old = t.known_at AND m.old = t.filed_at WHERE {_RESTAMPABLE} AND {keep}"
    )
    # The Form 25's own reason moves with its corrected acceptance. Independent
    # evidence never moves earlier, and no reason precedes the corrected filing.
    reason_new_known = (
        "CASE WHEN r.reason_source IN ('form25_provision', 'form25_text') "
        "AND r.known_at = m.old THEN m.new "
        "WHEN r.reason_source = 'eightk_item' THEN r.known_at "
        "ELSE greatest(r.known_at, m.new) END"
    )
    matched_reasons = (
        "FROM delisting_reasons r JOIN delistings t ON "
        "r.security_id = t.security_id AND r.delisting_form = t.form "
        "AND r.delisting_class_title = t.class_title "
        "AND r.delisting_exchange = t.exchange AND r.delisting_filed_at = t.filed_at "
        "JOIN _restamp_sids s ON s.security_id = t.security_id "
        "JOIN _restamp_delisting m ON m.subject = s.cik AND m.form = t.form "
        "AND m.class_title = t.class_title AND m.exchange = t.exchange "
        f"AND m.old = t.known_at AND m.old = t.filed_at WHERE {_RESTAMPABLE} AND {keep}"
    )
    refused: dict[str, str] = {}
    derived: dict[str, str] = {
        "securities": "m.session_moves AND t.security_id LIKE '%@%'",  # a successor's id
        "listings": "m.session_moves",  # valid_from: the session of the acceptance
        "facts": "m.date_moves AND t.as_of_date = m.old_day",  # the cap
        "delistings": f"m.date_moves AND t.effective_on = m.old_day + {_DEFAULT_EFFECTIVE_DAYS}",
    }
    for table, condition in derived.items():
        for (cik,) in conn.execute(
            f"SELECT DISTINCT s.cik {matched[table]} AND {condition}"
        ).fetchall():
            refused.setdefault(cik, f"{table}: a date column derived from the old date")
    for table in RESTAMP_TABLES:
        for (cik,) in conn.execute(
            f"SELECT DISTINCT any_value(s.cik) {matched[table]} GROUP BY t.rowid "
            "HAVING count(DISTINCT m.new) > 1"
        ).fetchall():
            refused.setdefault(cik, f"{table}: one row, two new stamps")
        keys = _RESTAMP_KEYS[table]
        same_key = " AND ".join(f"o.{k} = t.{k}" for k in keys)
        target = "o.known_at = m.new" + (" AND o.filed_at = m.new" if table == "delistings" else "")
        for (cik,) in conn.execute(
            f"SELECT DISTINCT s.cik {matched[table]} AND EXISTS "
            f"(SELECT 1 FROM {table} o WHERE {same_key} AND {target})"
        ).fetchall():
            refused.setdefault(cik, f"{table}: a row is already stored at the new stamp")
    for (cik,) in conn.execute(
        "SELECT DISTINCT s.cik "
        f"{matched_reasons} AND EXISTS (SELECT 1 FROM delisting_reasons o "
        "WHERE o.security_id = r.security_id AND o.delisting_form = r.delisting_form "
        "AND o.delisting_class_title = r.delisting_class_title "
        "AND o.delisting_exchange = r.delisting_exchange "
        f"AND o.delisting_filed_at = m.new AND o.known_at = {reason_new_known})"
    ).fetchall():
        refused.setdefault(cik, "delisting_reasons: a revision is already stored at the new key")
    for (cik,) in conn.execute(
        f"SELECT DISTINCT s.cik {matched_reasons} "
        "AND r.reason_source NOT IN ('form25_provision', 'form25_text') "
        "AND ((m.new < m.old AND r.known_at >= m.new AND r.known_at <= m.old) "
        "OR (m.new > m.old AND r.known_at > m.old AND r.known_at < m.new))"
    ).fetchall():
        refused.setdefault(cik, "delisting_reasons: evidence between the corrected stamps")
    for (cik,) in conn.execute(
        "SELECT any_value(cik) FROM (SELECT DISTINCT s.cik, r.rowid, r.security_id, "
        "r.delisting_form, "
        "r.delisting_class_title, r.delisting_exchange, m.new, "
        f"{reason_new_known} AS new_known {matched_reasons}) "
        "GROUP BY security_id, delisting_form, delisting_class_title, "
        "delisting_exchange, new, new_known HAVING count(*) > 1"
    ).fetchall():
        refused.setdefault(cik, "delisting_reasons: revisions would share a new key")
    _stage_filing_index_changes(conn, moving, filed)
    for cik, why in _filing_index_refusals(conn, filed).items():
        refused.setdefault(cik, why)
    if refused:
        conn.executemany("INSERT INTO _restamp_refused VALUES (?)", [[c] for c in sorted(refused)])
    refused_ids = frozenset(
        r[0]
        for r in conn.execute(
            "SELECT security_id FROM _restamp_sids WHERE cik IN (SELECT unnest(?))",
            [sorted(refused)],
        ).fetchall()
    )

    before = {t: _security_ids(conn, t) for t in RESTAMP_TABLES}
    moved: dict[str, int] = {}
    (reason_count,) = conn.execute(
        f"SELECT count(DISTINCT r.rowid) {matched_reasons}"
    ).fetchone() or (0,)
    moved["delisting_reasons"] = int(reason_count)
    if reason_count:
        # The episode key is a stored revision too, even when an 8-K's own
        # evidence acceptance stays fixed; record this ingest of the new key.
        conn.execute(
            "UPDATE delisting_reasons SET delisting_filed_at = u.new, "
            "known_at = u.new_known, reason_known_at = u.new_known, ingested_at = ? "
            "FROM (SELECT DISTINCT r.rowid AS rid, m.new AS new, "
            f"{reason_new_known} AS new_known "
            f"{matched_reasons}) u WHERE delisting_reasons.rowid = u.rid",
            [ingested_at],
        )
    for table in RESTAMP_TABLES:
        (count,) = conn.execute(f"SELECT count(DISTINCT t.rowid) {matched[table]}").fetchone() or (
            0,
        )
        moved[table] = int(count)
        if not count:
            continue
        stamps = "known_at = u.new" + (", filed_at = u.new" if table == "delistings" else "")
        # A moved fact with a later ingest of its accession stored, or a revision
        # (a row stamped at its own ingest, never moved) at its own, keeps its
        # `ingested_at`: else `facts_as_of`'s latest-ingest rule would regroup
        # the accession's ingests and change reads after the revision (#2970).
        revised = (
            ", (SELECT min(r.ingested_at) FROM facts r WHERE r.security_id = t.security_id "
            "AND r.fact_name = t.fact_name AND r.class_member IS NOT DISTINCT FROM t.class_member "
            "AND r.filing_accession IS NOT DISTINCT FROM t.filing_accession "
            "AND (r.ingested_at > t.ingested_at OR (r.ingested_at = t.ingested_at "
            "AND r.known_at = r.ingested_at))) AS revised"
            if table == "facts"
            else ""
        )
        new_ingest = (
            "CASE WHEN u.revised IS NULL THEN ? ELSE facts.ingested_at END"
            if table == "facts"
            else "?"
        )
        conn.execute(
            f"UPDATE {table} SET {stamps}, ingested_at = {new_ingest} "
            f"FROM (SELECT DISTINCT t.rowid AS rid, m.new AS new{revised} "
            f"{matched[table]}) u WHERE {table}.rowid = u.rid",
            [ingested_at],
        )
    moved["filing_index"] = _move_filing_index(conn, ingested_at)
    for temp in _RESTAMP_TEMPS:
        conn.execute(f"DROP TABLE {temp}")
    after = {t: _security_ids(conn, t) for t in RESTAMP_TABLES}
    if after != before:
        changed = sorted(t for t in RESTAMP_TABLES if after[t] != before[t])
        raise RuntimeError(f"restamp changed the security_ids of {', '.join(changed)}")
    return RestampResult(
        moved=moved, refused=refused, changes=len(moving), refused_securities=refused_ids
    )


#: The temp tables one restamp builds and drops.
_RESTAMP_TEMPS = (
    "_restamp_cik",
    "_restamp_delisting",
    "_restamp_sids",
    "_restamp_refused",
    "_restamp_accession",
)

#: The `filing_index` rows a change matches: its `(cik, accession)`, the old
#: stamp as `accepted_at`, EDGAR `filing` provenance, a CIK not refused.
_FILING_INDEX_MATCH = (
    "FROM filing_index t JOIN _restamp_accession a ON a.cik = t.cik "
    "AND a.accession = t.accession AND a.old = t.accepted_at "
    "WHERE t.source = 'edgar' AND t.provenance = 'filing' "
    "AND t.cik NOT IN (SELECT cik FROM _restamp_refused) "
    "AND a.subject NOT IN (SELECT cik FROM _restamp_refused)"
)


def _stage_filing_index_changes(
    conn: duckdb.DuckDBPyConnection,
    moving: Sequence[ManifestRow],
    filed: Mapping[str, DelistingFiling],
) -> None:
    """The moving changes as `_restamp_accession(cik, accession, old, new,
    subject)`, the `(cik, accession)` match path of the `filing_index` rows
    (T318b). `subject` is a Form 25's subject CIK (else the filer's): a refused
    subject keeps the index row where its derived rows stay."""
    conn.execute(
        "CREATE TEMP TABLE _restamp_accession "
        "(cik VARCHAR, accession VARCHAR, old TIMESTAMPTZ, new TIMESTAMPTZ, subject VARCHAR)"
    )
    rows = sorted(
        {
            (c.cik, c.accession, c.old_stamp, c.new_stamp, filed[c.accession].cik)
            if c.accession in filed
            else (c.cik, c.accession, c.old_stamp, c.new_stamp, c.cik)
            for c in moving
        }
    )
    if rows:
        conn.executemany("INSERT INTO _restamp_accession VALUES (?, ?, ?, ?, ?)", rows)


def _filing_index_refusals(
    conn: duckdb.DuckDBPyConnection, filed: Mapping[str, DelistingFiling]
) -> dict[str, str]:
    """CIK -> why, for the accessions the `filing_index` rows cannot move: a
    stored accession (matched on the old stamp) with a revision whose
    `known_at` is at or before the new stamp, which would leave the revision
    known before its own acceptance, or two changes giving it different new
    stamps. The CIK named is the accession's subject (a Form 25's subject, else
    the filer), so the accession's derived rows and its index rows never move
    apart; a Form 25's filer keeps its other accessions moving (#2807)."""
    why_by_accession: dict[tuple[str, str], str] = {}
    for cik, accession in conn.execute(
        "SELECT DISTINCT t.cik, t.accession "
        "FROM filing_index t JOIN _restamp_accession a ON a.cik = t.cik "
        "AND a.accession = t.accession AND a.old = t.accepted_at "
        "WHERE t.known_at > t.accepted_at AND a.new >= t.known_at"
    ).fetchall():
        why_by_accession[(cik, accession)] = (
            "the new acceptance is at or after a revision's known_at"
        )
    for cik, accession in conn.execute(
        "SELECT DISTINCT a.cik, a.accession FROM _restamp_accession a "
        "WHERE EXISTS (SELECT 1 FROM _restamp_accession b WHERE b.cik = a.cik "
        "AND b.accession = a.accession AND b.old = a.old AND b.new <> a.new)"
    ).fetchall():
        why_by_accession.setdefault((cik, accession), "one accession, two new stamps")
    named: dict[str, list[str]] = {}
    for (cik, accession), why in sorted(why_by_accession.items()):
        # A Form 25's subject is refused (its delisting stays with the index row);
        # the filing exchange is not, so its other accessions still move (#2807).
        target = filed[accession].cik if accession in filed else cik
        named.setdefault(target, []).append(f"{accession} ({why})")
    return {
        cik: "filing_index: accession " + "; ".join(items) for cik, items in sorted(named.items())
    }


def _move_filing_index(conn: duckdb.DuckDBPyConnection, ingested_at: datetime) -> int:
    """Move every revision of each matched, unrefused accession; the rows moved.
    The earliest row (`known_at = accepted_at`) takes the new stamp as both;
    a later row takes it as `accepted_at` and keeps its `known_at`."""
    (count,) = conn.execute(f"SELECT count(DISTINCT t.rowid) {_FILING_INDEX_MATCH}").fetchone() or (
        0,
    )
    if count:
        conn.execute(
            "UPDATE filing_index SET accepted_at = u.new, ingested_at = ?, "
            "known_at = CASE WHEN filing_index.known_at = filing_index.accepted_at "
            "THEN u.new ELSE filing_index.known_at END "
            f"FROM (SELECT DISTINCT t.rowid AS rid, a.new AS new {_FILING_INDEX_MATCH}) u "
            "WHERE filing_index.rowid = u.rid",
            [ingested_at],
        )
    return int(count)


#: Each restamped table's UNIQUE key without `known_at`: a moved row must not
#: land on a stored row with the same key at the new stamp.
_RESTAMP_KEYS: dict[str, tuple[str, ...]] = {
    "securities": ("security_id",),
    "listings": ("security_id", "ticker", "exchange", "valid_from"),
    "classifications": ("security_id", "rule"),
    "facts": ("security_id", "fact_name", "as_of_date", "class_member"),
    "delistings": ("security_id", "form", "class_title", "exchange"),
}


def _security_ids(conn: duckdb.DuckDBPyConnection, table: str) -> frozenset[str]:
    return frozenset(
        r[0] for r in conn.execute(f"SELECT DISTINCT security_id FROM {table}").fetchall()
    )


#: Why a rebuild is refused while the switch is off: it would delete the
#: table and re-ingest nothing.
_REBUILD_NEEDS_SWITCH = (
    "rebuild_statement_facts needs edgar.statement_facts_enabled: with the switch off "
    "it would delete every statement_facts row and re-ingest none"
)

#: Why a filing-events rebuild is refused while its switch is off (#1358).
_REBUILD_EVENTS_NEEDS_SWITCH = (
    "rebuild_filing_events needs edgar.filing_events_enabled: with the switch off "
    "it would delete every filing_events row and re-ingest none"
)

#: `statement_facts`' columns, in schema order (the bulk insert's frame).
_STATEMENT_COLUMNS: tuple[str, ...] = (
    "cik",
    "fact_name",
    "xbrl_tag",
    "period_start",
    "period_end",
    "period_days",
    "value",
    "unit",
    "form",
    "filing_accession",
    "basis",
    "comparative",
    "known_at",
    "ingested_at",
    "source",
    "provenance",
)

#: The adapter's own `statement_*` counts (spec "Ingest"), set by the fetch
#: pass only and read from the unwrapped source as `_source_counts` reads.
_STATEMENT_SOURCE_COUNTS: tuple[str, ...] = (
    "unstampable",
    "conflicts",
    "non_usd",
    "malformed",
    "none",
    "payload_trails",
    "no_parsed_rows",
)

#: A statement fact's key: `(fact_name, period_end, period_days)` within a CIK.
StatementKey = tuple[str, date, int]

#: A conflict on the source's `statement_conflict_keys`, as the ingest looks
#: it up: `(accession, fact_name, period_end, period_days)`.
ConflictKey = tuple[str, str, date, int]

GROSS_PROFIT, REVENUE, COST_OF_REVENUE = "gross_profit", "revenue", "cost_of_revenue"
#: The financial-revenue fact (#1556) and its constituents. Kept out of the
#: `revenue` key so no financial concept can interact with `revenue` or
#: `gross_profit`.
REVENUE_FINANCIAL = "revenue_financial"
NET_INTEREST_INCOME, NONINTEREST_INCOME = "net_interest_income", "noninterest_income"

#: `_derived_candidates`' two-tag derivations: the target fact, its two
#: constituent facts and the operator joining them. Both are `basis = derived`
#: rows from one filing and period; `gross_profit = revenue - cost_of_revenue`
#: (spec decision (e), #660) and, for a financial issuer, `revenue_financial =
#: net_interest_income + noninterest_income` (#1556). The target is dropped
#: when the filing carries it reported. Public so `health`'s
#: `statement_derived_matches_components` checks the same table.
DERIVED_FACTS: tuple[tuple[str, str, str, str], ...] = (
    (GROSS_PROFIT, REVENUE, COST_OF_REVENUE, "-"),
    (REVENUE_FINANCIAL, NET_INTEREST_INCOME, NONINTEREST_INCOME, "+"),
)


@dataclass(frozen=True)
class StatementVintage:
    """A stored key's vintage, as the first-vintage pass compares against it."""

    known_at: datetime
    value: float
    accession: str


@dataclass
class StatementCounts:
    """The ingest's own `statement_*` run-row counts (spec "Ingest"); the
    adapter's are read from it. `deleted` is set by a rebuild only."""

    added: int = 0
    held: int = 0
    vintage_late: int = 0
    restated: int = 0
    derived: int = 0
    deleted: int | None = None
    kept_empty_read: list[str] | None = None

    def add(self, other: StatementCounts) -> None:
        """Fold one CIK's counts into the run's."""
        self.added += other.added
        self.held += other.held
        self.vintage_late += other.vintage_late
        self.restated += other.restated
        self.derived += other.derived

    def message(self, source: FilingSource) -> str:
        """`"; statement_added: N, ..."` for the run row (`health.statement_counts`
        reads it back), with the adapter's counts `source` exposes."""
        figures = [("added", self.added)]
        if self.deleted is not None:
            figures.append(("deleted", self.deleted))
        figures += [
            ("held", self.held),
            ("vintage_late", self.vintage_late),
            ("restated", self.restated),
            ("derived", self.derived),
        ]
        for name in _STATEMENT_SOURCE_COUNTS:
            value = getattr(source, f"statement_{name}", None)
            if value is not None:
                figures.append((name, int(value)))
        text = ", ".join(f"statement_{name}: {n}" for name, n in figures)
        if self.kept_empty_read is not None:
            text += ", " + _kept_figure("statement_", self.kept_empty_read)
        return "; " + text


def _statement_key(record: StatementFactRecord) -> StatementKey:
    return (record.fact_name, record.period_end, record.period_days)


def statement_fact_rows(
    records: Iterable[StatementFactRecord],
    stored: Mapping[StatementKey, StatementVintage],
    conflicts: Container[ConflictKey],
    *,
    ingested_at: datetime,
) -> tuple[list[Row], StatementCounts]:
    """One CIK's new `statement_facts` rows (first vintages, spec amendment
    2026-10-03 "First vintage" and "Derived gross profit") and its counts.

    Stamped records are taken filing by filing in acceptance order (then
    accession). A key in `stored`, or stored earlier in this pass, skips:
    from the vintage's own accession silently, accepted before the vintage
    as `vintage_late`, else with a different value as `restated`. An unstored
    key is **held** for the rest of the pass when an unstamped record of it
    (`accepted_at = None`) has `filed` on or before the carrier's (a same-day
    tie holds); `held` counts each holding entry once. After a filing's
    reported keys, each period it carries both constituents of a
    `DERIVED_FACTS` pair for, in one unit, whose stored vintages are both this
    filing's, and for which it carries no reported target and `conflicts`
    lists none, yields a `derived` candidate (the difference or sum, tags
    joined by the operator): `gross_profit` from `revenue` and
    `cost_of_revenue`, and, for a financial issuer, `revenue_financial` from
    `net_interest_income` and `noninterest_income` (#1556). Each is subject to
    the same stored and held rules; a stored key skips it uncounted. The
    financial fact is separate from `revenue`, so no financial concept can
    interact with `revenue` or `gross_profit`. Raises `ValueError` for a
    record accepted after `ingested_at`."""
    records = list(records)
    unstamped: dict[StatementKey, list[StatementFactRecord]] = defaultdict(list)
    filings: dict[tuple[datetime, str], list[StatementFactRecord]] = defaultdict(list)
    for record in records:
        if record.accepted_at is None:
            unstamped[_statement_key(record)].append(record)
        else:
            filings[(record.accepted_at, record.accession)].append(record)
    vintages = dict(stored)
    held: set[StatementKey] = set()
    holders: set[tuple[str, StatementKey]] = set()
    counts = StatementCounts()
    rows: list[Row] = []

    def holds(key: StatementKey, filed: date) -> bool:
        found = [u for u in unstamped.get(key, ()) if u.filed <= filed]
        holders.update((u.accession, key) for u in found)
        if found:
            held.add(key)
        return key in held

    def store(key: StatementKey, row: Row) -> None:
        if row["known_at"] > ingested_at:
            raise ValueError(
                f"{row['filing_accession']}: accepted_at {row['known_at'].isoformat()} is after "
                f"ingested_at {ingested_at.isoformat()}"
            )
        rows.append(row)
        vintages[key] = StatementVintage(row["known_at"], row["value"], row["filing_accession"])

    for (accepted_at, accession), filing in sorted(filings.items()):
        for record in filing:
            key = _statement_key(record)
            vintage = vintages.get(key)
            if vintage is not None:
                if vintage.accession == accession:
                    continue
                if accepted_at < vintage.known_at:
                    counts.vintage_late += 1
                elif record.value != vintage.value:
                    counts.restated += 1
                continue
            if not holds(key, record.filed):
                store(key, _statement_row(record, ingested_at))
        for row in _derived_candidates(filing, vintages, conflicts, ingested_at):
            key = (row["fact_name"], row["period_end"], row["period_days"])
            filed = row.pop("_filed")
            if key not in vintages and not holds(key, filed):
                store(key, row)
                counts.derived += 1
    counts.held = len(holders)
    counts.added = len(rows)
    return rows, counts


def _statement_row(record: StatementFactRecord, ingested_at: datetime) -> Row:
    return {
        "cik": record.cik,
        "fact_name": record.fact_name,
        "xbrl_tag": record.xbrl_tag,
        "period_start": record.period_start,
        "period_end": record.period_end,
        "period_days": record.period_days,
        "value": record.value,
        "unit": record.unit,
        "form": record.form,
        "filing_accession": record.accession,
        "basis": "reported",
        "comparative": record.comparative,
        "known_at": record.accepted_at,
        "ingested_at": ingested_at,
        "source": "edgar",
        "provenance": "filing",
    }


def _derived_candidates(
    filing: Sequence[StatementFactRecord],
    vintages: Mapping[StatementKey, StatementVintage],
    conflicts: Container[ConflictKey],
    ingested_at: datetime,
) -> list[Row]:
    """`filing`'s derived rows (`statement_fact_rows`), one per derivable
    period of each `DERIVED_FACTS` pair, each with a `_filed` entry for the
    hold rule. `comparative` follows the Periods rule over the periods the
    filing can derive, per duration class and per fact; nothing is derived
    from constituents whose stored vintages are not both this filing's (the
    same-filing rule, so a financial-revenue sum never mixes filings)."""
    by_period: dict[tuple[date, int], dict[str, StatementFactRecord]] = defaultdict(dict)
    for record in filing:
        by_period[(record.period_end, record.period_days)][record.fact_name] = record
    out: list[Row] = []
    for fact_name, left_name, right_name, operator in DERIVED_FACTS:
        pairs = {
            period: (facts[left_name], facts[right_name])
            for period, facts in by_period.items()
            if left_name in facts and right_name in facts
        }
        latest: dict[int, date] = {}
        for end, days in pairs:
            kind = duration_class(days)
            latest[kind] = max(latest.get(kind, end), end)
        for (end, days), (left, right) in sorted(pairs.items()):
            accession = left.accession
            if (
                left.unit != right.unit
                or fact_name in by_period[(end, days)]
                or (accession, fact_name, end, days) in conflicts
                or any(
                    (vintage := vintages.get(_statement_key(r))) is None
                    or vintage.accession != accession
                    for r in (left, right)
                )
            ):
                continue
            row = _statement_row(left, ingested_at)
            row.update(
                fact_name=fact_name,
                xbrl_tag=f"{left.xbrl_tag}{operator}{right.xbrl_tag}",
                value=(left.value + right.value if operator == "+" else left.value - right.value),
                basis="derived",
                comparative=end < latest[duration_class(days)],
                _filed=max(left.filed, right.filed),
            )
            out.append(row)
    return out


class _ConflictIndex:
    """The source's `statement_conflict_keys` as `ConflictKey`s, indexed as
    the list grows (each per-CIK read restores its CIK's entries, assigning a
    fresh list when the read changed them -- #1566: a shrink alone missed an
    equal-length restore; a source without the attribute has none)."""

    def __init__(self, source: FilingSource) -> None:
        self._source = source
        self._keys: set[ConflictKey] = set()
        self._listed: Sequence[StatementConflict] = ()
        self._seen = 0

    def keys(self) -> set[ConflictKey]:
        listed = getattr(self._source, "statement_conflict_keys", ())
        if listed is not self._listed or len(listed) < self._seen:
            # a fresh list (a per-CIK read restored its entries) or a shorter one:
            # index from the start again
            self._keys.clear()
            self._seen = 0
        for conflict in listed[self._seen :]:
            self._keys.add(
                (conflict.accession, conflict.fact_name, conflict.period_end, conflict.period_days)
            )
        self._seen = len(listed)
        self._listed = listed
        return self._keys


def _write_statement_facts(
    conn: duckdb.DuckDBPyConnection,
    filings: FilingSource,
    ciks: Sequence[str],
    ingested_at: datetime,
    *,
    rebuild: bool,
) -> StatementCounts:
    """The write phase (module docstring): per CIK, one `statement_facts`
    read, its stored keys, its new rows, and one bulk insert, holding one
    CIK's records at a time. With `rebuild`, a CIK whose read returned
    records has its stored rows deleted first, in the same transaction
    (#2956); a CIK whose read is empty (a missing cache) keeps its rows and,
    if it had any, is counted `rebuild_kept_empty_read`."""
    total = StatementCounts()
    if rebuild:
        total.deleted = 0
        total.kept_empty_read = []
    conflicts = _ConflictIndex(_unwrap(filings))
    for cik in ciks:
        records = filings.statement_facts(cik)
        if not records:
            if total.kept_empty_read is not None and _has_rows(conn, "statement_facts", cik):
                total.kept_empty_read.append(cik)
            continue
        if total.deleted is not None:
            deleted = conn.execute("DELETE FROM statement_facts WHERE cik = ?", [cik]).fetchone()
            total.deleted += int(deleted[0]) if deleted else 0
        rows, counts = statement_fact_rows(
            records, _stored_vintages(conn, cik), conflicts.keys(), ingested_at=ingested_at
        )
        if rows:
            insert_statement_frame(conn, statement_frame(rows))
        total.add(counts)
    return total


#: How many of a rebuild's kept CIKs its run message lists by number (#2956).
_KEPT_CIKS_LISTED = 5


def _has_rows(conn: duckdb.DuckDBPyConnection, table: str, cik: str) -> bool:
    """Whether `table` (`statement_facts` or `filing_events`) stores a row for `cik`."""
    return (
        conn.execute(f"SELECT 1 FROM {table} WHERE cik = ? LIMIT 1", [cik]).fetchone() is not None
    )


def _kept_figure(prefix: str, kept: Sequence[str]) -> str:
    """`"<prefix>rebuild_kept_empty_read: N"`, with the first CIKs in
    parentheses when any is kept (#2956)."""
    figure = f"{prefix}rebuild_kept_empty_read: {len(kept)}"
    if kept:
        figure += f" (first: {' '.join(kept[:_KEPT_CIKS_LISTED])})"
    return figure


def _stored_vintages(
    conn: duckdb.DuckDBPyConnection, cik: str
) -> dict[StatementKey, StatementVintage]:
    return {
        (name, end, days): StatementVintage(known_at, value, accession)
        for name, end, days, known_at, value, accession in conn.execute(
            "SELECT fact_name, period_end, period_days, known_at, value, filing_accession "
            "FROM statement_facts WHERE cik = ?",
            [cik],
        ).fetchall()
    }


def statement_frame(rows: Sequence[Mapping[str, Any]]) -> pa.Table:
    """`rows` as one Arrow frame in `statement_facts`' column order."""
    return pa.table({column: [row[column] for row in rows] for column in _STATEMENT_COLUMNS})


def insert_statement_frame(conn: duckdb.DuckDBPyConnection, frame: pa.Table) -> None:
    """Insert `frame` into `statement_facts` in one statement. Its timestamp
    columns are checked once for the frame, not per row: a column without a
    time zone (a naive timestamp) raises `TypeError` before the insert."""
    for column in ("known_at", "ingested_at"):
        kind = frame.schema.field(column).type
        if not pa.types.is_timestamp(kind) or kind.tz is None:
            raise TypeError(f"statement_facts.{column} must be tz-aware timestamps, got {kind}")
    conn.register("_statement_rows", frame)
    try:
        conn.execute("INSERT INTO statement_facts BY NAME SELECT * FROM _statement_rows")
    finally:
        conn.unregister("_statement_rows")


#: `filing_events`' columns, in schema order (the bulk insert's frame; #1358).
_EVENT_COLUMNS: tuple[str, ...] = (
    "cik",
    "accession",
    "form",
    "items",
    "accepted_at",
    "known_at",
    "ingested_at",
    "source",
    "provenance",
)

#: The adapter's own `filing_events_*` counts (spec amendment #1358, "Ingest,
#: config and health"), read from the unwrapped source after the write, each
#: only when the source exposes it (a fixture source has none).
_EVENT_SOURCE_COUNTS: tuple[str, ...] = ("unstamped", "items_missing", "clock_suspect")


@dataclass
class FilingEventCounts:
    """The ingest's own `filing_events_*` run-row counts (#1358). `before`
    and `after` (the table's row counts) are set by a rebuild only."""

    added: int = 0
    not_yet_known: int = 0
    before: int | None = None
    after: int | None = None
    kept_empty_read: list[str] | None = None

    def message(self, source: FilingSource) -> str:
        """`"; filing_events_added: N, ..."` for the run row
        (`health.filing_event_counts` reads it back), with the adapter's
        counts `source` exposes."""
        figures = [("added", self.added), ("not_yet_known", self.not_yet_known)]
        if self.before is not None and self.after is not None:
            figures += [("before", self.before), ("after", self.after)]
        for name in _EVENT_SOURCE_COUNTS:
            value = getattr(source, f"filing_events_{name}", None)
            if value is not None:
                figures.append((name, int(value if isinstance(value, int) else len(value))))
        text = ", ".join(f"filing_events_{name}: {n}" for name, n in figures)
        if self.kept_empty_read is not None:
            text += ", " + _kept_figure("filing_events_", self.kept_empty_read)
        return "; " + text


def filing_event_rows(
    records: Iterable[FilingEvent],
    stored: Container[str],
    forms: Container[str],
    *,
    ingested_at: datetime,
) -> tuple[list[Row], int]:
    """One CIK's new `filing_events` rows and its not-yet-known count
    (module docstring): a record whose form is outside `forms`, or whose
    accession is in `stored` (or already taken in this batch), adds
    nothing; one accepted after `ingested_at` is skipped and counted,
    never clamped. `known_at` is the record's `accepted_at`."""
    rows: list[Row] = []
    taken: set[str] = set()
    not_yet_known = 0
    for record in records:
        if record.form not in forms or record.accession in stored or record.accession in taken:
            continue
        if record.accepted_at > ingested_at:
            not_yet_known += 1
            continue
        taken.add(record.accession)
        rows.append(
            {
                "cik": record.cik,
                "accession": record.accession,
                "form": record.form,
                "items": record.items,
                "accepted_at": record.accepted_at,
                "known_at": record.accepted_at,
                "ingested_at": ingested_at,
                "source": "edgar",
                "provenance": "filing",
            }
        )
    return rows, not_yet_known


def _write_filing_events(
    conn: duckdb.DuckDBPyConnection,
    filings: FilingSource,
    ciks: Sequence[str],
    ingested_at: datetime,
    forms: frozenset[str],
    *,
    rebuild: bool,
) -> FilingEventCounts:
    """The filing-events write (module docstring): per CIK, one
    `filing_events` read, its stored accessions, its new rows, and one bulk
    insert. With `rebuild`, record the counts before and after, and delete a
    CIK's stored rows only once its read returned records, in the same
    transaction (#2956); a CIK whose read is empty keeps its rows and, if it
    had any, is counted `rebuild_kept_empty_read`."""
    total = FilingEventCounts()
    if rebuild:
        total.before = _event_count(conn)
        total.kept_empty_read = []
    for cik in ciks:
        records = filings.filing_events(cik)
        if not records:
            if total.kept_empty_read is not None and _has_rows(conn, "filing_events", cik):
                total.kept_empty_read.append(cik)
            continue
        if rebuild:
            conn.execute("DELETE FROM filing_events WHERE cik = ?", [cik])
        stored = {
            accession
            for (accession,) in conn.execute(
                "SELECT accession FROM filing_events WHERE cik = ?", [cik]
            ).fetchall()
        }
        rows, not_yet_known = filing_event_rows(records, stored, forms, ingested_at=ingested_at)
        total.not_yet_known += not_yet_known
        if rows:
            _insert_event_frame(conn, rows)
            total.added += len(rows)
    if rebuild:
        total.after = _event_count(conn)
    return total


def _event_count(conn: duckdb.DuckDBPyConnection) -> int:
    row = conn.execute("SELECT count(*) FROM filing_events").fetchone()
    return int(row[0]) if row else 0


def _insert_event_frame(conn: duckdb.DuckDBPyConnection, rows: Sequence[Mapping[str, Any]]) -> None:
    """Insert `rows` into `filing_events` in one statement; a timestamp
    column without a time zone raises `TypeError` before the insert."""
    frame = pa.table({column: [row[column] for row in rows] for column in _EVENT_COLUMNS})
    for column in ("accepted_at", "known_at", "ingested_at"):
        kind = frame.schema.field(column).type
        if not pa.types.is_timestamp(kind) or kind.tz is None:
            raise TypeError(f"filing_events.{column} must be tz-aware timestamps, got {kind}")
    conn.register("_event_rows", frame)
    try:
        conn.execute("INSERT INTO filing_events BY NAME SELECT * FROM _event_rows")
    finally:
        conn.unregister("_event_rows")


_MEMBER_CLASS = re.compile(r"Class([A-Z])(?![a-z])")
#: A title naming its class by letter: "Class B Common Stock", or one that
#: starts "Series C" ("Series C common stock": Liberty Broadband, Liberty
#: TripAdvisor; #1166). "Series" only leads, so a common title that mentions
#: "Series A Junior Participating Preferred Stock Purchase Rights" names no class.
_TITLE_CLASS = re.compile(r"\bclass ([a-z])\b|^\s*series ([a-z])\b")


def _title_letter(title: str) -> str | None:
    """The class letter `title` names (`_TITLE_CLASS`), upper case, or `None`."""
    match = _TITLE_CLASS.search(title.lower())
    return (match.group(1) or match.group(2)).upper() if match else None


def fact_rows(
    records: Iterable[FactRecord],
    master: MasterBuild,
    classes: ClassificationBuild,
    *,
    ingested_at: datetime,
    class_member_overrides: Mapping[str, str] | None = None,
    class_member_link: bool = False,
    dead_class_filings: int = 4,
    lettered_member_max_minor_share: float = 0.001,
    cover_pages_at: Mapping[str, Sequence[datetime]] | None = None,
) -> tuple[tuple[Row, ...], tuple[FactRecord, ...]]:
    """`facts` rows for `records`, and the records no security could take.

    Candidates are the CIK's **common** classes, by the classification in
    force at the fact's acceptance (no later knowledge picks the class),
    without a class whose successor is known by then (`MasterBuild.successions`)
    and without a dead class: one that no cover page known at the acceptance
    has shown since another candidate first appeared on one
    (`MasterBuild.shown`; a de-SPAC's old SPAC common, still classified
    common with no Form 25, beside the merged company's new class, #1165);
    a listed preferred, warrant or note never takes shares. A fact whose
    member names a class letter (`us-gaap:CommonClassBMember`) goes to the
    one common class whose listing title names that letter ("Class B Common
    Stock", "Series B common stock") and was known by the fact's acceptance
    (a retracted listing row is skipped, #3405), or whose cover-page title
    known at the fact's acceptance does (`MasterBuild.class_titles`: a class
    first listed as "Common Stock" and retitled "Class A Common Stock" later,
    #1166), and is unmatched if none does (an unlisted class). Any other
    fact (undimensioned, or a member with no letter) goes to the sole common
    class, and is unmatched when there are several: a total is no one
    class's shares. `class_member_overrides` (`edgar.class_member_overrides`,
    #1169) names, per CIK, a member whose facts go to the sole common class
    like an undimensioned fact, although no title names its letter (an
    owner-reviewed exception, never a general rule). Raises `ValueError` for a
    record accepted after `ingested_at`.

    `class_member_link` (`edgar.class_member_link`, #1682 T190d; off, every
    row is as above) adds three rules, each read as of the fact's acceptance
    `t` (nothing known after `t` links, kills or revives a class):

    1. A fact the rules above leave unmatched goes to the one candidate its
       member links (`universe.member_links_title`) over the candidate's
       titles known at `t`: its listing titles, its cover-page titles and the
       slug of a class id (`<cik>:<slug>`) whose `securities` row is known
       (BF's `NonvotingCommonStock` on "Class B Common Stock (nonvoting)").
    2. A lettered common member (`CommonClassA`) still unmatched goes to the
       sole candidate with a listing known at `t` when no candidate's title
       or slug known at `t` names any class letter, provided the filing
       carries two or more class members for the fact on that date, every
       one a lettered common member, it
       carries no undimensioned value for the fact, the member holds the
       filing's largest value, and every other member is at most
       `lettered_member_max_minor_share` of it (a nominal class: IBKR's 100
       and SPG's 8,000 Class B shares beside their listed `CommonClassA`;
       those stay unmatched). A filing tagging its listed
       class `CommonStock`, or whose other class is not nominal (Ford's,
       Weber's or DKS's Class B), links nothing by this rule: the largest
       lettered member is not always the listed class (census on #1723).
    3. The dead-class rule by missed pages, for an undimensioned total
       only: a candidate shown on a cover page known at `t`, but on none of
       the CIK's last `dead_class_filings` cover pages known at `t`
       (`cover_pages_at`: per CIK, each periodic cover page's acceptance, a
       page listing nothing left out as `MasterBuild.shown` leaves it),
       while another candidate is shown on one of them, stops being a
       candidate (WBD's old Series B and C after the 2022 merger) for a
       total the rules above leave unmatched. A fact that lands without it
       lands as before (Lithia's unlisted Class B keeps its `CommonClassB`
       facts), and a dimensioned member never lands by it (Constellation's
       Class 1 shares stay off its Class A). With fewer pages known, or no
       `cover_pages_at`, no class dies by this rule.

    While two or more candidates remain, a total, or a member linking no
    candidate or two, stays unmatched.
    """
    if dead_class_filings < 1:
        raise ValueError(f"dead_class_filings must be at least 1, got {dead_class_filings}")
    if not 0 < lettered_member_max_minor_share < 1:
        raise ValueError(
            "lettered_member_max_minor_share must be in (0, 1), "
            f"got {lettered_member_max_minor_share}"
        )
    records = list(records)
    kinds: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    for row in sorted(classes.classifications, key=lambda r: r["known_at"]):
        kinds[row["security_id"]].append((row["known_at"], row["security_type"]))
    by_cik: dict[str, list[str]] = defaultdict(list)
    for row in master.securities:
        if not row["benchmark"]:
            by_cik[row["cik"]].append(row["security_id"])
    succeeded = {s.predecessor_id: s.known_at for s in master.successions}

    spans: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    for span in master.shown:
        spans[span.security_id].append((span.first_at, span.last_at))
    first_shown = {sid: min(at for at, _ in runs) for sid, runs in spans.items()}

    def dead_at(sid: str, others: list[str], t: datetime) -> bool:
        """`sid` was shown on a cover page known at `t`, but on none from
        the first page showing another of `others` (known at `t`) to `t`.
        A span starting by `t` and reaching that page puts `sid` on it, as
        spans run over consecutive pages; a class never shown by `t` (a
        snapshot-only listing) is never dead."""
        runs = [(start, end) for start, end in spans.get(sid, []) if start <= t]
        if not runs:
            return False
        for other in others:
            appeared = first_shown.get(other)
            if appeared is None or appeared > t or other == sid:
                continue
            if all(end < appeared for _, end in runs):
                return True
        return False

    def common_at(cik: str, t: datetime, *, missed: bool = False) -> list[str]:
        """The CIK's classes classified `common` by the latest row known at
        `t`, less any whose successor (new equity, #820) is known at `t` and
        any dead at `t` (#1165); with `missed`, also less any dead by rule 3
        of the class-member link (T190d)."""
        out = []
        for sid in by_cik.get(cik, []):
            if sid in succeeded and succeeded[sid] <= t:
                continue
            known = [kind for at, kind in kinds[sid] if at <= t]
            if known and known[-1] == "common":
                out.append(sid)
        alive = [sid for sid in out if not dead_at(sid, out, t)]
        if missed and cover_pages_at is not None:
            gone = _missed_pages(alive, spans, cover_pages_at.get(cik, ()), t, dead_class_filings)
            alive = [sid for sid in alive if sid not in gone]
        return alive

    letters: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    for row in master.listings:
        if row.get("retracted", False):
            continue
        letter = _title_letter(row["class_title"] or "")
        if letter:
            letters[row["security_id"]].append((row["known_at"], letter))
    titled: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    for title in master.class_titles:
        letter = _title_letter(title.title)
        if letter:
            titled[title.security_id].append((title.known_at, letter))

    def letters_at(sid: str, t: datetime) -> set[str]:
        """Letters named by live listing and cover-page titles known at `t`."""
        return {letter for at, letter in (*letters[sid], *titled[sid]) if at <= t}

    linker = _ClassLinker(master) if class_member_link else None
    largest = (
        _largest_lettered_members(records, lettered_member_max_minor_share)
        if class_member_link
        else {}
    )
    rows: list[Row] = []
    unmatched: list[FactRecord] = []
    for record in records:
        if record.accepted_at > ingested_at:
            raise ValueError(
                f"{record.accession}: accepted_at {record.accepted_at.isoformat()} is after "
                f"ingested_at {ingested_at.isoformat()}"
            )
        member = _MEMBER_CLASS.search(record.class_member)
        override = _MEMBER_CLASS.search((class_member_overrides or {}).get(record.cik, ""))
        if member and override and member.group(1) == override.group(1):
            member = None  # the owner named this member the sole common class's
        # Rule 3 (`missed`) only places a total the other rules leave
        # unmatched: a class missing from the pages (an unlisted Class B)
        # keeps the facts it already takes.
        ids: list[str] = []
        third = class_member_link and not record.class_member
        for missed in (False, True) if third else (False,):
            candidates = common_at(record.cik, record.accepted_at, missed=missed)
            ids = candidates
            if member:
                ids = [sid for sid in ids if member.group(1) in letters_at(sid, record.accepted_at)]
            if linker is not None and len(ids) != 1 and record.class_member:
                ids = linker.link(record, candidates, largest)
            if len(ids) == 1:
                break
        if record.fact_name not in FACT_NAMES or len(ids) != 1:
            unmatched.append(record)
            continue
        rows.append(
            {
                "security_id": ids[0],
                "fact_name": FACT_NAMES[record.fact_name],
                "as_of_date": record.as_of_date,
                "class_member": record.class_member,
                "value": record.value,
                "filing_accession": record.accession,
                "known_at": record.accepted_at,
                "ingested_at": ingested_at,
                "source": "edgar",
                "provenance": "filing",
            }
        )
    return tuple(rows), tuple(unmatched)


def _lettered_common(member: str) -> str | None:
    """The class letter of a common member naming one (`CommonClassA`,
    `ClassBCommonStock`), else `None`: rule 2 of the class-member link
    (T190d) reads only these, never `ClassBExchangeableShares`."""
    match = _MEMBER_CLASS.search(member)
    return match.group(1) if match and "common" in member.lower() else None


#: (CIK, accession, fact name, as-of date): one filing's values for one fact
#: on one date, rule 2's unit (T190d).
_FilingKey = tuple[str, str, str, date]


def _largest_lettered_members(
    records: Sequence[FactRecord], max_minor_share: float
) -> dict[_FilingKey, str]:
    """Per (CIK, accession, fact name, as-of date), the member rule 2 may
    place (T190d): the filing's largest, when that filing carries two or
    more class members for the fact on that date (a lone lettered member is
    no evidence the other class is nominal), every one a lettered common
    member, the filing carries no undimensioned value for
    the fact (a total beside one class: BioAtla's unlisted Class B beside
    its 32M total, #1727), the largest is positive and unique, and every
    other member is at most `max_minor_share` of it."""
    top: dict[_FilingKey, dict[str, float]] = defaultdict(dict)
    totals: set[_FilingKey] = set()
    for record in records:
        key = (record.cik, record.accession, record.fact_name, record.as_of_date)
        if not record.class_member:
            totals.add(key)
            continue
        held = top[key]
        held[record.class_member] = max(held.get(record.class_member, record.value), record.value)
    out: dict[_FilingKey, str] = {}
    for key, values in top.items():
        if key in totals or any(_lettered_common(member) is None for member in values):
            continue
        best = max(values.values())
        winners = [member for member, value in values.items() if value == best]
        if len(values) < 2 or len(winners) != 1 or best <= 0:
            continue
        if all(v <= max_minor_share * best for m, v in values.items() if m != winners[0]):
            out[key] = winners[0]
    return out


def _missed_pages(
    alive: Sequence[str],
    spans: Mapping[str, Sequence[tuple[datetime, datetime]]],
    pages: Sequence[datetime],
    t: datetime,
    n: int,
) -> set[str]:
    """The candidates in `alive` dead at `t` by rule 3 of the class-member
    link (T190d): each shown on a cover page known at `t` but on none of the
    CIK's last `n` listing pages known at `t` (`pages`), while another of
    `alive` is shown on one of them. A page is a listing page of the CIK, so
    a class is shown on it exactly when one of its spans covers it."""
    known = sorted(p for p in pages if p <= t)
    if len(known) < n:
        return set()
    window = known[-n:]

    def on(sid: str, page: datetime) -> bool:
        return any(start <= page <= end for start, end in spans.get(sid, ()))

    shown_by_t = {sid for sid in alive if any(start <= t for start, _ in spans.get(sid, ()))}
    missing = {sid for sid in shown_by_t if not any(on(sid, p) for p in window)}
    present = {sid for sid in alive if any(on(sid, p) for p in window)}
    return missing if present else set()


class _ClassLinker:
    """Rules 1 and 2 of `fact_rows`' class-member link (T190d), over the
    titles, slugs and listings each candidate has at the fact's acceptance."""

    def __init__(self, master: MasterBuild) -> None:
        self._titles: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
        self._listed: dict[str, datetime] = {}
        for row in master.listings:
            if row.get("retracted", False):
                continue
            sid, at = row["security_id"], row["known_at"]
            if row["class_title"]:
                self._titles[sid].append((at, row["class_title"]))
            self._listed[sid] = min(self._listed.get(sid, at), at)
        for title in master.class_titles:
            self._titles[title.security_id].append((title.known_at, title.title))
        for row in master.securities:
            sid = row["security_id"]
            if ":" in sid:
                self._titles[sid].append((row["known_at"], sid.split(":", 1)[1].replace("-", " ")))

    def titles_at(self, sid: str, t: datetime) -> list[str]:
        """`sid`'s listing and cover-page titles and its slug, known at `t`."""
        return [title for at, title in self._titles.get(sid, ()) if at <= t]

    def link(
        self,
        record: FactRecord,
        candidates: Sequence[str],
        largest: Mapping[_FilingKey, str],
    ) -> list[str]:
        """The candidates rule 1, else rule 2, gives `record` (`fact_rows`)."""
        t = record.accepted_at
        titles = {sid: self.titles_at(sid, t) for sid in candidates}
        linked = [
            sid
            for sid in candidates
            if any(member_links_title(record.class_member, title) for title in titles[sid])
        ]
        if linked:
            return linked
        if _lettered_common(record.class_member) is None:
            return []
        key = (record.cik, record.accession, record.fact_name, record.as_of_date)
        if largest.get(key) != record.class_member:
            return []
        if any(_title_letter(title) for sid in candidates for title in titles[sid]):
            return []
        return [sid for sid in candidates if self._listed.get(sid, _NEVER) <= t]


_NEVER = datetime.max.replace(tzinfo=UTC)


# --- the price chunk --------------------------------------------------------


@dataclass(frozen=True)
class _PriceFetch:
    """The daily price chunk's fetch pass, ready to write."""

    bars: tuple[Bar, ...]
    runs: tuple[tuple[date, date], ...]
    gap_days: tuple[date, ...]
    actions: tuple[CorporateAction, ...]
    symbol_changes: tuple[SymbolChange, ...]
    mergers: tuple[Merger, ...]
    merger_report: ActionsReport | None
    action_window: tuple[date, date]
    covered: tuple[date, date]
    ingested_at: datetime
    message: str


def _fetch_prices(
    settings: Settings,
    prices: PriceSource,
    now: datetime,
    clock: Callable[[], datetime],
    *,
    recover_gaps: bool = True,
) -> _PriceFetch:
    """The price side's fetch pass (#173): names and the action replay plan
    from short read-only connections, bars and actions fetched with no store
    connection open, then the staleness checks. Raises `LookupError` with no
    live reference listing and `_Stale` as in the module docstring."""
    session = expected_session(now, settings)
    symbol = settings.ingest.reference_symbol
    reference: str | None = None
    master_seen: datetime | None = None
    fetch: set[str] = set()
    listed: set[str] = set()
    static_only: set[str] = set()
    may_count: set[str] | None = None
    read_at = now
    missed: list[date] = []
    gap_only: set[str] = set()
    if Path(settings.store.path).exists():
        with _price_read(settings) as conn:
            # Read the store as of now, after the EDGAR chunk committed (its snapshot
            # rows are stamped at their fetch time, which can be after the run began).
            read_at = ensure_tz_aware_utc(clock(), field_name="clock()")
            fetch, listed, static_only, may_count, reference = _price_names(
                conn, read_at, session, settings
            )
            # #4153: the newest listing this read saw, so a later gap scan treats as new
            # exactly the listings this run could not see (`_edgar_gap_names`).
            master_seen = newest_listing_stamp(conn)
            missed = _missed_sessions(conn, settings, session, reference, fetch)
            if missed:
                # #1572: a name delisted inside the gap is fetched for the missed
                # sessions it still traded on (its last bars), never for `session`.
                gap_only = _price_names(conn, read_at, missed[0], settings)[0] - fetch
        if recover_gaps:
            # Keep the bounded gap scan off the master read: one more lock
            # wait is possible, but neither read holds the other open.
            try:
                with _price_read(settings) as conn:
                    edgar_gaps, expired_gaps = _edgar_gap_names(
                        conn, settings, read_at, session, set(missed)
                    )
                scan_note = ""
            except Exception as exc:
                edgar_gaps, expired_gaps = {}, []
                scan_note = f"edgar-gap scan skipped: {type(exc).__name__}"
        else:
            edgar_gaps, expired_gaps = {}, []
            scan_note = ""
    else:
        edgar_gaps, expired_gaps = {}, []
        scan_note = ""
    if reference is None:
        raise LookupError(f"reference symbol {symbol} has no live listing at {session}")
    ids = sorted(fetch)
    every = sorted(fetch | gap_only)
    request_runs = _fetch_runs([*missed, session])
    write_runs = _fetch_runs(sorted([*missed, *edgar_gaps, session]))
    bars: list[Bar] = []
    for first, last in request_runs:
        bars += [
            bar
            for bar in prices.bars(every if first < session else ids, first, last)
            if first <= bar.session <= last
            and not (bar.session == session and bar.security_id in gap_only)
        ]
    gap_bars: list[Bar] = []
    gap_names: set[str] = set()
    gap_days: list[date] = []
    gap_notes = [f"edgar-gap expired {day.isoformat()}" for day in expired_gaps]
    if scan_note:
        gap_notes.insert(0, scan_note)
    for day, names in edgar_gaps.items():
        try:
            day_bars = prices.bars(sorted(names), day, day)
        except Exception as exc:
            gap_notes.append(f"edgar-gap backfill skipped {day.isoformat()}: {type(exc).__name__}")
            continue
        gap_bars.extend(bar for bar in day_bars if bar.session == day and bar.security_id in names)
        gap_names.update(names)
        gap_days.append(day)
    normal_window = (request_runs[0][0].replace(day=1), session)
    action_window = (
        (
            min(normal_window[0], *(day.replace(day=1) for day in gap_days)),
            session,
        )
        if gap_days
        else normal_window
    )
    action_ids = sorted(set(every) | gap_names)
    try:
        actions = prices.corporate_actions(action_ids, *action_window)
    except Exception as exc:
        if not gap_names:
            raise
        gap_notes.extend(
            f"edgar-gap backfill skipped {day.isoformat()}: {type(exc).__name__}"
            for day in gap_days
        )
        gap_bars.clear()
        gap_names.clear()
        gap_days.clear()
        action_window = normal_window
        actions = prices.corporate_actions(every, *action_window)
    action_summary = prices.resolution_summary()
    # A name change is asked for by `process_date` from one lag before the
    # month (#1665 review): one processed on a month's last session is
    # stamped the next session's close, so the next month's first run must
    # still ask for it. Identity makes the overlap add nothing.
    lag = timedelta(days=settings.alpaca.actions_process_lag_days)
    changes = prices.symbol_changes(every, normal_window[0] - lag, normal_window[1])
    change_summary = prices.resolution_summary()
    # Mergers (#1762): one symbol-less request over `process_date` from one lag
    # before the session, because an acquiree is usually delisted before Alpaca
    # processes its record and so is absent from `every`. Identity makes the
    # overlap with earlier runs add nothing.
    mergers = prices.mergers(session - lag, session)
    merger_report = prices.last_actions_report
    merger_summary = prices.resolution_summary()
    have = {bar.security_id for bar in bars if bar.session == session}
    try:
        with _price_read(settings) as conn:
            plan = _replay_plan(conn, actions, action_window)
            stale_ids = stale_listed(conn, read_at, session, listed - have, reference, settings)
        actions, covered = _replay_actions(prices, actions, action_window, plan)
    except Exception as exc:
        if not gap_names:
            raise
        gap_notes.extend(
            f"edgar-gap backfill skipped {day.isoformat()}: {type(exc).__name__}"
            for day in gap_days
        )
        gap_bars.clear()
        gap_days.clear()
        action_window = normal_window
        actions = prices.corporate_actions(every, *action_window)
        with _price_read(settings) as conn:
            plan = _replay_plan(conn, actions, action_window)
            stale_ids = stale_listed(conn, read_at, session, listed - have, reference, settings)
        actions, covered = _replay_actions(prices, actions, action_window, plan)
    ingested_at = ensure_tz_aware_utc(clock(), field_name="clock()")  # revisions: when fetched
    bars.extend(replace(bar, known_at=ingested_at) for bar in gap_bars)
    if reference not in have:
        raise _Stale(f"reference symbol {symbol} ({reference}) has no bar for {session}")
    counted, missing, reported = _staleness(listed, have, static_only, may_count, stale_ids)
    share = len(missing) / len(counted) if counted else 0.0
    limit = settings.ingest.max_missing_share
    if share > limit:
        raise _Stale(
            f"{len(missing)} of {len(counted)} listed names ({share:.1%}, over {limit:.1%}) "
            f"have no bar for {session}: {', '.join(missing[:10])}{_reported_note(reported)}"
        )
    if stale := _dark_stale(listed, reported, settings, f"for {session}"):
        raise _Stale(stale)
    _check_caught_up(bars, missed, reference, set(counted) & have, limit)
    message = (
        f"{len(bars)} bars and {len(actions)} actions for {len(every)} names; "
        f"{len(missing)} of {len(counted)} listed names missing{_reported_note(reported)}; "
        f"{_catchup_note(missed)}"
    )
    if gap_notes:
        message = "; ".join(gap_notes) + "; " + message
    if master_seen is not None:
        # First, so the message cap never cuts it (#4153, `_master_seen`).
        stamp = ensure_tz_aware_utc(master_seen, field_name="master_seen")
        message = f"{_MASTER_SEEN}{stamp.isoformat()}; {message}"
    if action_summary:
        message += f"; {action_summary}"
    # The name-change call repeats the resolver's line; keep only its own parts.
    seen = set(action_summary.split("; "))
    if extra := [part for part in change_summary.split("; ") if part and part not in seen]:
        message += f"; {'; '.join(extra)}"
    seen |= set(change_summary.split("; "))
    if extra := [part for part in merger_summary.split("; ") if part and part not in seen]:
        message += f"; {'; '.join(extra)}"
    return _PriceFetch(
        tuple(bars),
        tuple(write_runs),
        tuple(gap_days),
        tuple(actions),
        tuple(changes),
        tuple(mergers),
        merger_report,
        action_window,
        covered,
        ingested_at,
        message,
    )


def _check_caught_up(
    bars: Sequence[Bar], missed: Sequence[date], reference: str, base: set[str], limit: float
) -> None:
    """Raise `_Stale` unless every `missed` session came back whole (#1572):
    the reference symbol's bar, and no more than `limit` (`ingest.max_missing_share`)
    of `base` (the counted names with a bar at the expected session) without
    one. A thin caught-up session would count as stored and never be fetched
    again, so the run fails naming it and the command that clears it."""
    held: dict[date, set[str]] = defaultdict(set)
    for bar in bars:
        held[bar.session].add(bar.security_id)
    thin = [
        day
        for day in missed
        if reference not in held[day] or (base and len(base - held[day]) / len(base) > limit)
    ]
    if thin:
        raise _Stale(
            f"the missed sessions {', '.join(day.isoformat() for day in thin)} came back "
            f"without the reference bar or over the {limit:.1%} missing share; run "
            f"tradepartner ingest --source alpaca --backfill --since {thin[0].isoformat()}, "
            f"then {_PLAIN_INGEST_STEP}"
        )


_PLAIN_INGEST_STEP = (
    "one plain `tradepartner ingest --source alpaca`: the backfill's bars do not "
    "count for paper's staleness check, so paper halts stale_data until a "
    "daily ingest run is ok (#2181)"
)


def _stored_sessions(
    conn: duckdb.DuckDBPyConnection,
    session: date,
    reference: str | None = None,
    names: Collection[str] = (),
    limit: float = 1.0,
    recent: int = 0,
) -> set[date]:
    """The `prices_daily` sessions at or before `session` the store holds
    whole (#1572, #3329). Without `reference` that is every session holding a
    bar of any security. With it, a session counts as stored only when the
    reference symbol has a bar and no more than `limit`
    (`ingest.max_missing_share`) of `names` (those with a bar on or before
    that session, so a later listing is not missing earlier) lack one: a stray
    bar must not hide a missed session. Only the `recent` sessions before
    `session` are held to that (the window a daily run can re-fetch, from
    `alpaca.max_catchup_sessions`); an older session with any bar stays stored,
    so history thinner than today's share is not re-fetched.

    The names still trading are those with a bar in that window plus those on
    the latest session before it that holds a bar of any `names` entry other
    than `reference` (#3377). Without the second part a window holding only
    the reference's bars would shrink the trading set to the reference alone,
    every such session would pass the share test, and a price outage that
    left only the reference bar would never be caught up. A name that went
    dark before that anchor session still is not counted missing; one that
    stopped on it is, which can only make a session read as missed (a refetch
    of a session, never a skipped one). The anchor is a bar already stored at
    or before `session`, so nothing after the run's moment is read."""
    stored = {
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT session FROM prices_daily WHERE session <= ?", [session]
        ).fetchall()
    }
    if reference is None:
        return stored
    wanted = set(names)
    sessions = all_sessions()
    oldest = sessions[max(0, bisect_left(sessions, session) - recent)]
    # Name lists are read only for the window and the anchor session (#3377),
    # never the whole history. The anchor is the latest session before the
    # window holding a bar of a name other than the reference.
    rows = conn.execute(
        "SELECT session, list(DISTINCT security_id) FROM prices_daily "
        "WHERE (session >= ? AND session <= ?) OR session = ("
        "SELECT max(session) FROM prices_daily WHERE session < ? "
        "AND security_id IN (SELECT unnest(?))) GROUP BY session",
        [oldest, session, oldest, sorted(wanted - {reference})],
    ).fetchall()
    # The names still trading: those with a bar inside the window or on the
    # anchor. A name dark since before it is not "missing" from a session (the
    # daily check leaves dark names out of its share too, #784).
    active: set[str] = set().union(*(wanted.intersection(held) for _, held in rows))
    firsts = conn.execute(
        "SELECT min(session) FROM prices_daily WHERE session <= ? "
        "AND security_id IN (SELECT unnest(?)) GROUP BY security_id",
        [session, sorted(active)],
    ).fetchall()
    starts = sorted(row[0] for row in firsts)
    whole = {day for day in stored if day < oldest}
    for day, held in rows:
        if day < oldest or reference not in held:
            continue
        base = bisect_right(starts, day)
        present = len(active.intersection(held))
        if base and (base - present) / base > limit:
            continue
        whole.add(day)
    return whole


def _missed_sessions(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    session: date,
    reference: str | None = None,
    names: Collection[str] = (),
) -> list[date]:
    """The XNYS sessions after the store's first stored bar and before
    `session` that the store lacks, oldest first (#1572): what a daily run
    must leave stored to report `ok`. Empty on a store with no prices at
    all and on one complete through the previous session. The expected
    session is not here: every run fetches it. With `reference` and the
    fetched `names`, a session counts as stored only when it is whole
    (`_stored_sessions`, #3329); a first bar alone starts the span.

    More than `alpaca.max_catchup_sessions` of them is a lapse this path
    must not paper over: `_Stale` names them and the `--backfill --since`
    command that clears them (`backfill.backfill`)."""
    anything = _stored_sessions(conn, session)
    if not anything:
        return []
    stored = _stored_sessions(
        conn,
        session,
        reference,
        names,
        settings.ingest.max_missing_share,
        settings.alpaca.max_catchup_sessions,
    )
    sessions = all_sessions()
    span = sessions[bisect_right(sessions, min(anything)) : bisect_left(sessions, session)]
    missed = [day for day in span if day not in stored]
    bound = settings.alpaca.max_catchup_sessions
    if len(missed) > bound:
        raise _Stale(
            f"{len(missed)} XNYS sessions from {missed[0].isoformat()} to "
            f"{missed[-1].isoformat()} have no bar, over the {bound}-session catch-up "
            f"bound (alpaca.max_catchup_sessions): "
            f"{', '.join(day.isoformat() for day in missed[:10])}"
            f"{f' and {len(missed) - 10} more' if len(missed) > 10 else ''}; "
            f"run tradepartner ingest --source alpaca --backfill --since "
            f"{missed[0].isoformat()}, then {_PLAIN_INGEST_STEP}"
        )
    return missed


#: The price run message's lead clause: the newest `listings.ingested_at` its master
#: read saw (#4153).
_MASTER_SEEN = "master_seen="


def _master_seen(message: str | None, finished_at: datetime | None) -> datetime | None:
    """The newest listing stamp a price run's master read saw, from its message; a row
    written before #4153 has none and falls back to the run's `finished_at`."""
    # Anywhere among the clauses: the gap-write recovery puts its notes in front.
    # The last match: the run's own clause is the latest one written (safety on #4156).
    found = re.findall(rf"(?:^|; ){_MASTER_SEEN}([^;]+)", message or "")
    if found:
        text = found[-1].strip()
        try:
            return ensure_tz_aware_utc(datetime.fromisoformat(text), field_name="master_seen")
        except (ValueError, TypeError):
            pass
    return finished_at


def _edgar_gap_names(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    now: datetime,
    session: date,
    missed: set[date],
) -> tuple[dict[date, set[str]], list[date]]:
    """Bounded EDGAR-gap names and sessions expiring from the lookback.

    A listing is attempted once, after the last OK price fetch, unless that
    fetch reported an exception for its gap day. Empty provider answers are
    not retried. Existing bars and the current master enforce eligibility.

    Every `ok` price evening in the lookback is a candidate, not only one whose
    run's EDGAR chunk failed (#4153): the scheduled price job runs before the
    EDGAR job, so a listing that job adds after the price fetch (`ingested_at`
    past the fetch) missed that evening's bar, as one a failed EDGAR chunk
    held back did. "New" is past the newest listing stamp that run's master
    read saw (`_master_seen`), not past its finish: the EDGAR job stamps its
    rows at its fetch time, before it waits for the store, so a listing can be
    stamped before a price run finished yet committed after its read. A
    listing that read saw is never new to it.
    """
    sessions = all_sessions()
    index = bisect_left(sessions, session)
    limit = settings.ingest.edgar_gap_lookback_sessions
    prior = sessions[max(0, index - limit) : index]
    expiring = sessions[index - limit - 1] if index > limit else None
    if not prior and expiring is None:
        return {}, []
    earliest = expiring or prior[0]
    evenings = conn.execute(
        "SELECT TRY_CAST(chunk_cursor AS DATE), finished_at, message FROM ingestion_runs "
        "WHERE source = ? AND mode = ? AND status = ? "
        "AND TRY_CAST(chunk_cursor AS DATE) >= ? "
        "AND TRY_CAST(chunk_cursor AS DATE) < ? "
        "ORDER BY TRY_CAST(chunk_cursor AS DATE) DESC, finished_at DESC",
        [PRICE_SOURCE, MODE, OK, earliest, session],
    ).fetchall()
    latest = conn.execute(
        "SELECT finished_at, message FROM ingestion_runs "
        "WHERE source = ? AND mode = ? AND status = ? "
        "ORDER BY finished_at DESC LIMIT 1",
        [PRICE_SOURCE, MODE, OK],
    ).fetchone()
    last_message = (latest[1] or "") if latest else ""
    last_fetch = _master_seen(last_message, latest[0]) if latest else None
    retry_scan = "edgar-gap scan skipped:" in last_message
    days: dict[date, datetime] = {}
    for day, finished_at, message in evenings:
        seen = _master_seen(message, finished_at)
        if day is not None and finished_at is not None and seen is not None:
            days.setdefault(day, seen)
    stored = {
        (day, sid)
        for day, sid in conn.execute(
            "SELECT DISTINCT session, security_id FROM prices_daily WHERE session IN "
            "(SELECT UNNEST(?::DATE[]))",
            [[*days]],
        ).fetchall()
    }
    gaps: dict[date, set[str]] = {}
    expired: list[date] = []
    for day, fetched_at in days.items():
        if day in missed or fetched_at is None:
            continue
        retry = f"edgar-gap backfill skipped {day.isoformat()}:" in last_message
        threshold = fetched_at if retry or retry_scan or day == expiring else last_fetch
        if threshold is None:
            continue
        new = {
            sid
            for (sid,) in conn.execute(
                "SELECT DISTINCT security_id FROM listings "
                "WHERE ingested_at > ? AND ingested_at <= ? AND valid_from <= ?",
                [threshold, now, day],
            ).fetchall()
        }
        if not new:
            continue
        eligible = _price_names(conn, now, day, settings)[0] & new
        if names := {sid for sid in eligible if (day, sid) not in stored}:
            if day == expiring:
                expired.append(day)
                continue
            gaps[day] = names
    return gaps, expired


def _fetch_runs(targets: Sequence[date]) -> list[tuple[date, date]]:
    """`targets` (distinct XNYS sessions, ascending) as its contiguous runs:
    one request per run asks for exactly the sessions it must leave stored
    (#1572), never a span over stored ones."""
    runs: list[tuple[date, date]] = []
    for day in targets:
        if runs and day == next_session(runs[-1][1]):
            runs[-1] = (runs[-1][0], day)
        else:
            runs.append((day, day))
    return runs


def _catchup_note(missed: Sequence[date]) -> str:
    """The run message's catch-up clause (#1572): the sessions this run
    fetched that the store lacked, or that there were none, so the state of
    the store's session coverage is visible in every run row."""
    if not missed:
        return "catch-up: none"
    count = f"{len(missed)} session" if len(missed) == 1 else f"{len(missed)} sessions"
    return f"catch-up: {count} ({', '.join(day.isoformat() for day in missed)})"


@contextmanager
def _price_read(settings: Settings) -> Iterator[duckdb.DuckDBPyConnection]:
    """`_read` for the price side's fetch pass. It reads before any
    `init_schema` (only a write migrates), so a store with no tables or an
    older schema fails plainly: run `edgar` or `all` first."""
    try:
        with _read(settings) as conn:
            yield conn
    except (duckdb.CatalogException, duckdb.BinderException) as exc:
        raise LookupError(
            f"the store's schema is not ready for the price side; run edgar or all first: {exc}"
        ) from exc


def _write_prices(conn: duckdb.DuckDBPyConnection, fetched: _PriceFetch) -> tuple[int, str]:
    """The price chunk's write: the fetched bars and actions, nothing fetched."""
    at = fetched.ingested_at
    added = 0
    for first, last in fetched.runs:
        added += _add_rows(
            conn,
            "prices_daily",
            [_bar_row(bar, at) for bar in fetched.bars if first <= bar.session <= last],
            ingested_at=at,
            current=True,
            where="AND session BETWEEN ? AND ?",
            params=[first, last],
        )
    stats: dict[str, int] = {}
    added += _add_actions(
        conn,
        fetched.actions,
        fetched.action_window,
        ingested_at=at,
        covered=fetched.covered,
        stats=stats,
    )
    added += _add_symbol_changes(conn, fetched.symbol_changes, ingested_at=at, stats=stats)
    added += _add_mergers(conn, fetched.mergers, ingested_at=at, stats=stats)
    _count_merger_report(stats, fetched.merger_report)
    counts = "; ".join(f"{key}={value}" for key, value in sorted(stats.items()))
    return added, fetched.message + (f"; {counts}" if counts else "")


@contextmanager
def _read(settings: Settings) -> Iterator[duckdb.DuckDBPyConnection]:
    """A short-lived read-only connection, retrying a writer's lock for
    `store.lock_retry_seconds` with `open_for_write`'s backoff (spec req 9),
    then `StoreLockedError`."""
    cfg = settings.store
    deadline = time.monotonic() + cfg.lock_retry_seconds
    delay = cfg.lock_retry_initial_delay_seconds
    while True:
        try:
            reader = open_read_only(settings)
            conn = reader.__enter__()
        except StoreLockedError as exc:
            if isinstance(exc.__cause__, duckdb.ConnectionException):
                raise  # this process holds the file: waiting never helps
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, cfg.lock_retry_max_delay_seconds)
            continue
        try:
            yield conn
        finally:
            reader.__exit__(None, None, None)
        return


STATIC = "snapshot_static"


def _counted(
    sid: str, row: Row, benchmarks: set[str], kinds: dict[str, str], settings: Settings
) -> bool:
    """Whether a live listing `row` puts `sid` in the staleness denominator:
    a benchmark, or a common name on one of `universe.exchanges` (OTC is not
    one, and the SIP feed has no OTC bars; #784)."""
    return sid in benchmarks or (
        kinds.get(sid) == "common" and on_universe_exchange(row, settings.universe.exchanges)
    )


def current_listings(
    rows: Iterable[Row], session: date, settings: Settings, *, alpaca: Collection[str] = ()
) -> dict[str, Row]:
    """Each security's current listing at `session` from listing-end `rows`
    (`listing_ends_as_of`): the one `prefer_current_listing` picks among
    rows starting on or before `session`, carrying `on_listed_exchange`
    (`on_list_ids`), so a newer secondary-quote row (`NYSE_CHICAGO`,
    `NYSETX`) does not take a security off the list while a row on it is
    live (universe rule 2; #2937), and `alpaca_listed` (#4103: its symbol is
    in `alpaca`, `alpaca_listed`'s set), so a row naming no exchange does
    not either while Alpaca lists the symbol on the list."""
    rows = list(rows)
    on_list = on_list_ids(rows, settings.universe.exchanges, session)
    listed = frozenset(alpaca)
    current: dict[str, Row] = {}
    for listed_row in rows:
        sid = listed_row["security_id"]
        row = {
            **listed_row,
            "on_listed_exchange": sid in on_list,
            "alpaca_listed": listed_on_alpaca(listed_row, listed, settings.alpaca.class_symbols),
        }
        if row["valid_from"] <= session and prefer_current_listing(row, current.get(sid), session):
            current[sid] = row
    return current


def alpaca_listed(
    conn: duckdb.DuckDBPyConnection, t: datetime, rows: Sequence[Row], settings: Settings
) -> frozenset[str]:
    """#4103: `universe.alpaca_listed_symbols` at `t`, read only when one of
    `rows` names no exchange (the only rows the set can keep on the list)."""
    if not any(not (row["exchange"] or "") or row["exchange"] == "NONE" for row in rows):
        return frozenset()
    return alpaca_listed_symbols(conn, t, settings.universe.exchanges)


def is_live(row: Mapping[str, Any], session: date) -> bool:
    """Whether a current listing `row` is live at `session`: listed, or
    transferred with no end or an end on or after `session`."""
    status, end = row["status"], row["end_session"]
    return bool(status == LISTED or (status == TRANSFERRED and (end is None or end >= session)))


def staleness_population(
    current: Mapping[str, Row],
    session: date,
    benchmarks: set[str],
    kinds: dict[str, str],
    settings: Settings,
) -> set[str]:
    """The daily ingest's staleness denominator at `session` (spec req 10;
    #784): the securities whose `current_listings` row is live and passes
    `_counted` (a benchmark, or a common name on `universe.exchanges`).
    `health.coverage` reads the same set (#4106), so the two never
    disagree on what "live" means."""
    return {
        sid
        for sid, row in current.items()
        if is_live(row, session) and _counted(sid, row, benchmarks, kinds, settings)
    }


def _types_known(conn: duckdb.DuckDBPyConnection, t: datetime) -> dict[str, set[str]]:
    """Every `security_type` of each security in a `classifications` row
    known at `t`: every revision, not only the latest, so a window before a
    later reclassification still fetches the name (#794). A bare date
    raises `TypeError`, a naive datetime `ValueError`."""
    t = _validate_t(t)
    types: dict[str, set[str]] = defaultdict(set)
    for sid, kind in conn.execute(
        "SELECT DISTINCT security_id, security_type FROM classifications WHERE known_at <= ?",
        [t],
    ).fetchall():
        types[sid].add(kind)
    return types


#: Classifier labels never fetched unless `universe.security_types` admits
#: them: debt (notes, debentures), preferreds, warrants, units and rights.
#: Everything else on `universe.exchanges` is fetched (owner, #802).
NOT_EQUITY = frozenset({"debt", "preferred", "warrant", "unit", "right"})


def _fetched(
    sid: str,
    row: Row,
    benchmarks: set[str],
    types: Mapping[str, set[str]],
    settings: Settings,
) -> bool:
    """Whether a listing `row` puts `sid` in the price fetch (#794): a
    benchmark, or a listing on one of `universe.exchanges` whose security
    has no classification yet or a `types` entry outside `NOT_EQUITY` (or
    in `universe.security_types`). Common, unclassifiable, spac, foreign,
    fund and depositary names are fetched; no OTC listing. A listing on one
    of `ingest.fetch_exchanges` (#4105; default none) is fetched the same
    way, without joining the universe or the staleness denominator. Wider
    than `_counted`, so every counted name is fetched."""
    if sid in benchmarks:
        return True
    on_list = on_universe_exchange(row, settings.universe.exchanges)
    if not on_list and row["exchange"] not in settings.ingest.fetch_exchanges:
        return False
    known = types.get(sid)
    skipped = NOT_EQUITY - set(settings.universe.security_types)
    return not known or not known <= skipped


def _may_count(
    conn: duckdb.DuckDBPyConnection,
    t: datetime,
    previous: tuple[date, date],
    earliest: Mapping[str, date],
    benchmarks: set[str],
) -> set[str] | None:
    """The names whose miss may count (#784, dark names): those with a bar
    in the `previous` chunk window already in the store at `t` (ingested by
    `t`, so nothing this chunk fetched and nothing a later run stamped; #796),
    those whose first listing in `earliest` (`_first_listed`) starts after
    it, and the benchmarks. `None`
    when the store holds no bar at all in `previous` (no previous chunk):
    then every miss counts."""
    first, last = previous
    had = {
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT security_id FROM prices_daily "
            "WHERE session BETWEEN ? AND ? AND ingested_at <= ?",
            [first, last, t],
        ).fetchall()
    }
    if not had:
        return None
    return had | benchmarks | {sid for sid, start in earliest.items() if start > last}


def _first_listed(earliest: dict[str, date], row: Row, settings: Settings) -> None:
    """Fold listing `row` into `earliest`, each security's first `valid_from`
    on one of `universe.exchanges` (`_may_count`'s new listings; #796, owner
    option ii a): a move between those exchanges is a transfer, never a new
    listing, while an up-listing from OTC starts the security's first one."""
    if row["exchange"] in settings.universe.exchanges:
        sid = row["security_id"]
        earliest[sid] = min(row["valid_from"], earliest.get(sid, row["valid_from"]))


SNAPSHOT_ONLY = "snapshot-only names with no rows"
DARK = "names with no bar in the previous chunk"
STALE_LISTINGS = "stale listings (no bar in gap.stale_listing_sessions)"


def _staleness(
    listed: Iterable[str],
    have: set[str],
    static_only: set[str],
    may_count: set[str] | None,
    stale: Container[str] = frozenset(),
) -> tuple[list[str], list[str], dict[str, list[str]]]:
    """`(counted, missing, reported)`. A listed name with no bar is reported
    by cause, and left out of both sides of the share, if it is in `stale`
    (`stale_listed`; #1234), or else if it is in
    `static_only` (listed only by `snapshot_static` spans, never a
    benchmark: its back-dated ticker may not be the one it traded under
    then; #784, owner option a), or else if `may_count` is not `None` and
    lacks it (dark since before this chunk: it counted once, in the chunk
    it went dark). Every other listed name counts and is missing if it has
    no bar."""
    absent = sorted(sid for sid in set(listed) if sid not in have)
    old = [sid for sid in absent if sid in stale]
    rest = [sid for sid in absent if sid not in stale]
    static = [sid for sid in rest if sid in static_only]
    dark = [
        sid
        for sid in rest
        if sid not in static_only and may_count is not None and sid not in may_count
    ]
    out = {*old, *static, *dark}
    counted = sorted(set(listed) - out)
    missing = [sid for sid in absent if sid not in out]
    return counted, missing, {STALE_LISTINGS: old, SNAPSHOT_ONLY: static, DARK: dark}


def stale_listed(
    conn: duckdb.DuckDBPyConnection,
    t: datetime,
    session: date,
    absent: Iterable[str],
    reference: str,
    settings: Settings,
) -> set[str]:
    """The `absent` listed names that are stale listings by the gap's rule
    (`gap.stale_listing_sessions`, ADR 0003 amendment #1199, applied to the
    ingest by #1234): a traded bar on or before `session` known at `t`, the
    last more than that many sessions before the `reference` symbol's own
    last traded bar so read (a store whose ingests lapsed as a whole has
    none). Never a benchmark or the reference symbol's id. A name that
    trades again counts again (a read, no state)."""
    benchmarks = {
        row["security_id"]
        for row in securities_as_of(conn, t).iter_rows(named=True)
        if row["benchmark"]
    }
    ids = {sid for sid in absent if sid not in benchmarks and sid != reference}
    return set(stale_listings_at(conn, t, session, ids, settings, anchor=reference))


def _dark_stale(
    listed: Sized, reported: Mapping[str, list[str]], settings: Settings, where: str
) -> str | None:
    """The stale message when the names `_staleness` reported rather than
    counted (dark and snapshot-only) are more than `ingest.max_dark_share`
    of the `listed` names (#796), else None. Stale listings (#1234) are on
    neither side. A gradual dropout leaves the
    missing share by going dark, so it is bounded here instead."""
    out = sorted(
        {sid for cause, names in reported.items() if cause != STALE_LISTINGS for sid in names}
    )
    total = len(listed) - len(reported.get(STALE_LISTINGS, ()))
    share = len(out) / total if total else 0.0
    limit = settings.ingest.max_dark_share
    if share <= limit:
        return None
    return (
        f"{len(out)} of {total} listed names ({share:.1%}, over {limit:.1%}) "
        f"are dark or snapshot-only {where}{_reported_note(reported)}"
    )


def _reported_note(reported: Mapping[str, list[str]]) -> str:
    """The run-message clauses naming `_staleness`'s reported names by
    cause (count and up to 10 names each), or `""`."""
    return "".join(
        f"; {len(names)} {cause} (not counted): {', '.join(names[:10])}"
        for cause, names in reported.items()
        if names
    )


def _price_names(
    conn: duckdb.DuckDBPyConnection, now: datetime, session: date, settings: Settings
) -> tuple[set[str], set[str], set[str], set[str] | None, str | None]:
    """Names to fetch (`_fetched` listings live or delisted from `session`
    on, and the reference), listed common and benchmark names (the staleness
    denominator), the listed names whose current listing is
    `snapshot_static` (benchmarks never), `_may_count` over the previous
    session, and the reference symbol's `security_id`, from each
    security's current listing."""
    earliest: dict[str, date] = {}
    rows = list(listing_ends_as_of(conn, now, settings).iter_rows(named=True))
    for row in rows:
        _first_listed(earliest, row, settings)
    current = current_listings(
        rows, session, settings, alpaca=alpaca_listed(conn, now, rows, settings)
    )
    kinds = {
        row["security_id"]: row["security_type"]
        for row in classifications_as_of(conn, now).iter_rows(named=True)
    }
    benchmarks = {
        row["security_id"]
        for row in securities_as_of(conn, now).iter_rows(named=True)
        if row["benchmark"]
    }
    types = _types_known(conn, now)
    fetch: set[str] = set()
    listed = staleness_population(current, session, benchmarks, kinds, settings)
    static_only = {
        sid for sid in listed if current[sid]["provenance"] == STATIC and sid not in benchmarks
    }
    reference = None
    for sid, row in current.items():
        status = row["status"]
        live = is_live(row, session)
        if live and row["ticker"] == settings.ingest.reference_symbol:
            reference = sid
        effective = row["effective_on"]
        ending = status == DELISTED and effective is not None and effective >= session
        if (live or ending) and _fetched(sid, row, benchmarks, types, settings):
            fetch.add(sid)
    if reference is not None:
        fetch.add(reference)
    before = previous_session(session)
    may_count = _may_count(conn, now, (before, before), earliest, benchmarks)
    return fetch, listed, static_only, may_count, reference


def _bar_row(bar: Bar, ingested_at: datetime) -> Row:
    return {
        "security_id": bar.security_id,
        "session": bar.session,
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
        "known_at": bar.known_at,
        "ingested_at": ingested_at,
        "source": bar.source,
        "provenance": "bar",
    }


def _action_row(action: CorporateAction, ingested_at: datetime) -> Row:
    return {
        "security_id": action.security_id,
        "action_type": str(action.action_type),
        "ex_date": action.ex_date,
        "ratio_or_amount": action.ratio_or_amount,
        "announced_at": action.announced_at,
        "source_action_id": action.source_action_id or "",
        "cancelled": action.cancelled,
        "known_at": action.known_at,
        "ingested_at": ingested_at,
        "source": action.source,
        "provenance": "action",
    }


# --- corporate actions by identity (#108, #181) ------------------------------

_Identity = tuple[Any, ...]


def _identity(row: Mapping[str, Any]) -> _Identity:
    """`CorporateAction.key` over a row: the source id when set ('' is none)."""
    if row["source_action_id"]:
        return (row["security_id"], "source_action_id", row["source_action_id"])
    return (row["security_id"], row["action_type"], row["ex_date"])


def _retracted_key(row: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """`row`'s logical key as `store.retracted_rows` keys it (an id-bearing action is
    one event across re-dated revisions)."""
    if row["source_action_id"]:
        return (str(row["security_id"]), str(row["source_action_id"]), "", "")
    return (str(row["security_id"]), "", str(row["action_type"]), str(row["ex_date"]))


def _same_action(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return all(a[c] == b[c] for c in _ACTION_VALUES)


def _stored_actions(
    conn: duckdb.DuckDBPyConnection, rows: Sequence[Row], window: tuple[date, date]
) -> dict[_Identity, list[Row]]:
    """Stored rows per identity, oldest first: those with an ex-date in
    `window`, and every row of an incoming source id whatever its ex-date."""
    ids = sorted({row["security_id"] for row in rows})
    source_ids = sorted({row["source_action_id"] for row in rows if row["source_action_id"]})
    cursor = conn.execute(
        "SELECT * FROM corporate_actions WHERE security_id IN (SELECT unnest(?)) "
        "AND (ex_date BETWEEN ? AND ? OR source_action_id IN (SELECT unnest(?)))",
        [ids, *window, source_ids],
    )
    names = [d[0] for d in cursor.description]
    history: dict[_Identity, list[Row]] = defaultdict(list)
    for values in cursor.fetchall():
        stored = dict(zip(names, values, strict=True))
        history[_identity(stored)].append(stored)
    for stored_rows in history.values():
        stored_rows.sort(key=lambda r: r["known_at"])
    return history


def _owner_withdrawals(conn: duckdb.DuckDBPyConnection) -> set[datetime]:
    """The `started_at` of every `action-retract` run (#2092): the
    `ingested_at` of each cancel or reinstatement the owner wrote."""
    rows = conn.execute(
        "SELECT started_at FROM ingestion_runs WHERE mode = ?", [ACTION_RETRACT_MODE]
    ).fetchall()
    return {started for (started,) in rows}


def _kept_withdrawal(row: Row, latest: Row, withdrawn: set[datetime]) -> bool:
    """Whether live `row` only repeats `latest`, an owner's cancel (#2092)."""
    return (
        bool(latest["cancelled"])
        and not row["cancelled"]
        and latest["ingested_at"] in withdrawn
        and _same_action({**row, "cancelled": True}, latest)
    )


def _cancel(latest: Row, ingested_at: datetime) -> Row:
    if ingested_at <= latest["known_at"]:
        raise ValueError(f"cancel at {ingested_at.isoformat()} would be back-dated")
    return {**latest, "cancelled": True, "known_at": ingested_at, "ingested_at": ingested_at}


def _outside(
    history: Mapping[_Identity, list[Row]], rows: Sequence[Row], window: tuple[date, date]
) -> list[date]:
    """Stored ex-dates outside `window` of the source ids in `rows`."""
    first, last = window
    ids = {_identity(row) for row in rows if row["source_action_id"]}
    return [
        stored["ex_date"]
        for identity in ids
        for stored in history.get(identity, [])
        if stored["action_type"] != "spinoff" and not first <= stored["ex_date"] <= last
    ]


_ReplayPlan = tuple[frozenset[_Identity], tuple[date, date]]


def _replay_plan(
    conn: duckdb.DuckDBPyConnection,
    actions: Sequence[CorporateAction],
    window: tuple[date, date],
) -> _ReplayPlan | None:
    """When a source id in `actions` (the source's answer for ex-dates in
    `window`) has stored rows with an ex-date outside `window`: those ids
    and the window widened to cover them; else `None`. Only reads `conn`.

    A replaying source filters each revision on its own ex-date, so the
    narrow answer could hold an older revision of a re-dated event and
    revert it; `_replay_actions` asks again over the widened window.
    """
    rows = [_action_row(action, action.known_at) for action in actions]  # only ids are read
    outside = _outside(_stored_actions(conn, rows, window), rows, window)
    if not outside:
        return None
    first, last = window
    ids = frozenset(_identity(row) for row in rows if row["source_action_id"])
    return ids, (min(first, *outside), max(last, *outside))


def _replay_actions(
    prices: PriceSource,
    actions: Sequence[CorporateAction],
    window: tuple[date, date],
    plan: _ReplayPlan | None,
) -> tuple[list[CorporateAction], tuple[date, date]]:
    """`actions` plus the source's answer for the plan's ids over its widened
    window, and the window the list covers (`covered` for `_add_actions`).
    Needs no store connection: backfill calls it with none open, so the
    extra request never holds the store."""
    if plan is None:
        return list(actions), window
    ids, wide = plan
    again = prices.corporate_actions(sorted({identity[0] for identity in ids}), *wide)
    extra = [a for a in again if a.key in ids]
    return [*actions, *extra], wide


def _add_actions(
    conn: duckdb.DuckDBPyConnection,
    actions: Sequence[CorporateAction],
    window: tuple[date, date],
    *,
    ingested_at: datetime,
    covered: tuple[date, date] | None = None,
    stats: dict[str, int] | None = None,
) -> int:
    """Write `actions` (from `_replay_actions`, covering ex-dates in
    `covered`, default `window`) by identity; return the rows added.

    Per identity the source's latest record known by `ingested_at` is its
    value now, under the revision rule of `_current` (a replayed revision
    recorded later waits for a later run; a stored identity with no such
    record is left as it is). If a source id has stored rows
    with an ex-date outside `covered` (the store changed after the replay
    was planned), nothing is written: `ValueError`, re-run. A cancel of an
    identity never stored adds nothing.

    Replacements are stamped at `ingested_at`, never at a first-seen proxy
    (look-ahead). A spin-off not yet knowable is skipped as before, but its
    stamp is first raised to `spinoff_known_at_floor(ex_date)` (#1712), so a
    stored spin-off is never stamped before the close of the session before
    its ex-date. A first-seen id row whose `(security_id, action_type,
    ex_date)` is a live stored id-less key cancels that key (once, however
    many ids share it). When exactly one live id-less key of a security and
    type in `window` is gone from the answer and exactly one new key of that
    security and type appears (id-less, or an id that cancelled nothing),
    the old key is cancelled: an id-less re-date, or an id-less key gaining
    an id and a new ex-date. Any first-seen row of a security and type with
    a cancel in this run is stamped at `ingested_at`, as the fixture
    contract requires. A stored key that is only absent stays live: absence
    is not a withdrawal. An id-less key re-dated out of `window` is not
    seen, so both keys stay live; sources with ids (Alpaca) avoid that.
    A row whose logical key is retracted and unrestored (`retracted_rows`) is not
    written and is counted `actions_retracted_skipped` (#4215); `restore` lifts it.
    A live record of an identity whose latest stored revision is a cancel
    an `action-retract` run wrote, with that cancel's type, ex-date and
    ratio, is not written and is counted `actions_retracted_kept` (#2092):
    the owner's withdrawal stands until the source changes the event.
    """
    groups: dict[_Identity, list[tuple[datetime, Row]]] = defaultdict(list)
    held = unrestored_action_keys(conn, [a.security_id for a in actions])
    for action in actions:
        row = _action_row(action, ingested_at)
        if _retracted_key(row) in held:
            # A repair moved this key out (`retracted_rows`, ADR 0029); the source still
            # serving it must not bring it back until `restore` (#4215).
            if stats is not None:
                stats["actions_retracted_skipped"] = stats.get("actions_retracted_skipped", 0) + 1
            continue
        if action.action_type.value == "spinoff":
            # A spin-off is stamped no earlier than health's floor (#1712):
            # max(source stamp, session_close(previous_session(ex_date))), the
            # same helper health's `spinoff_known_at_floor` rule reads.
            floor = spinoff_known_at_floor(action.ex_date)
            if floor is not None and row["known_at"] < floor:
                row["known_at"] = floor
            if row["known_at"] > ingested_at:
                if stats is not None:
                    stats["actions_not_yet_known"] = stats.get("actions_not_yet_known", 0) + 1
                continue
        groups[_identity(row)].append((action.known_at, row))
    rows: list[Row] = []
    for revisions in groups.values():
        # Raising a stamp to the floor must not reorder an identity's
        # revisions: in source-stamp order a newer revision is never stamped
        # before an older one, so a revision that moves the ex-date earlier
        # still wins (code-review on #1717).
        revisions.sort(key=lambda pair: pair[0])
        stamp: datetime | None = None
        for _, row in revisions:
            if stamp is not None and row["known_at"] < stamp:
                row["known_at"] = stamp
            stamp = row["known_at"]
            rows.append(row)
    history = _stored_actions(conn, rows, window)
    first, last = window
    lo, hi = covered or window
    stray = [ex for ex in _outside(history, rows, window) if not lo <= ex <= hi]
    if stray:
        raise ValueError(
            f"stored revisions with ex-dates {sorted(set(stray))} fall outside the replayed "
            f"window {lo}..{hi}; the store changed after the replay was planned, re-run"
        )

    records: dict[_Identity, list[Row]] = defaultdict(list)
    for row in sorted(rows, key=lambda r: r["known_at"]):
        records[_identity(row)].append(row)
    incoming: dict[_Identity, Row] = {}
    for identity, recs in records.items():
        known = [r for r in recs if r["known_at"] <= ingested_at]
        if known:
            incoming[identity] = known[-1]
        elif identity not in history:
            incoming[identity] = recs[-1]  # first seen but not knowable yet: refused below

    def live(identity: _Identity) -> Row | None:
        past = history.get(identity)
        return past[-1] if past and not past[-1]["cancelled"] else None

    new_rows: list[Row] = []
    cancelled: set[tuple[str, str]] = set()
    retired: set[_Identity] = set()
    first_seen: list[Row] = []
    withdrawn = _owner_withdrawals(conn)
    for identity, row in incoming.items():
        past = history.get(identity)
        if past and _kept_withdrawal(row, past[-1], withdrawn):
            if stats is not None:
                stats["actions_retracted_kept"] = stats.get("actions_retracted_kept", 0) + 1
            continue
        if past:
            revision = _current(row, past, ingested_at, _same_action)
            new_rows += revision
            if revision and row["cancelled"]:
                cancelled.add((row["security_id"], row["action_type"]))
                retired.add(identity)
        elif not row["cancelled"]:
            first_seen.append(row)

    unpaired: list[Row] = []
    for row in first_seen:
        group = (row["security_id"], row["action_type"])
        old = (*group, row["ex_date"])
        if not row["source_action_id"]:
            unpaired.append(row)
        elif old in retired:  # its id-less key is already cancelled in this run
            continue
        elif (latest := live(old)) is not None and old not in incoming:
            new_rows.append(_cancel(latest, ingested_at))  # an id-less key gaining an id
            cancelled.add(group)
            retired.add(old)
        else:
            unpaired.append(row)

    gone: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for identity in history:
        latest = live(identity)
        if (
            latest is not None
            and not latest["source_action_id"]
            and first <= latest["ex_date"] <= last
            and identity not in incoming
            and identity not in retired
        ):
            gone[(latest["security_id"], latest["action_type"])].append(latest)
    appeared: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for row in unpaired:
        appeared[(row["security_id"], row["action_type"])].append(row)
    for group, old_rows in gone.items():
        if len(old_rows) == 1 and len(appeared.get(group, [])) == 1:
            new_rows.append(_cancel(old_rows[0], ingested_at))
            cancelled.add(group)

    for row in first_seen:
        replaces = (row["security_id"], row["action_type"]) in cancelled
        new_rows.append({**row, "known_at": ingested_at} if replaces else dict(row))

    for new in new_rows:
        if new["known_at"] > ingested_at:
            raise ValueError(
                f"corporate_actions {_identity(new)}: known_at {new['known_at'].isoformat()} "
                f"is after ingested_at {ingested_at.isoformat()}; it is not knowable yet"
            )
        insert_row(conn, "corporate_actions", new)
    return len(new_rows)


def _symbol_change_row(change: SymbolChange, ingested_at: datetime) -> Row:
    return {
        "security_id": change.security_id,
        "old_symbol": change.old_symbol,
        "new_symbol": change.new_symbol,
        "old_cusip": change.old_cusip,
        "new_cusip": change.new_cusip,
        "process_date": change.process_date,
        "source_action_id": change.source_action_id,
        "known_at": change.known_at,
        "ingested_at": ingested_at,
        "source": change.source,
        "provenance": "action",
    }


def _symbol_change_identity(row: Mapping[str, Any]) -> _Identity:
    if row["source_action_id"]:
        return (row["security_id"], "source_action_id", row["source_action_id"])
    return (row["security_id"], row["old_symbol"], row["new_symbol"], row["process_date"])


def _add_symbol_changes(
    conn: duckdb.DuckDBPyConnection,
    changes: Sequence[SymbolChange],
    *,
    ingested_at: datetime,
    stats: dict[str, int] | None = None,
) -> int:
    """Write only newly knowable name changes and revisions of their identity."""
    ids = sorted({change.security_id for change in changes})
    if not ids:
        return 0
    cursor = conn.execute(
        "SELECT * FROM symbol_changes WHERE security_id IN (SELECT unnest(?))", [ids]
    )
    names = [column[0] for column in cursor.description]
    history: dict[_Identity, list[Row]] = defaultdict(list)
    for values in cursor.fetchall():
        row = dict(zip(names, values, strict=True))
        history[_symbol_change_identity(row)].append(row)
    for rows in history.values():
        rows.sort(key=lambda row: row["known_at"])
    incoming: dict[_Identity, Row] = {}
    for change in sorted(changes, key=lambda c: c.known_at):
        if change.known_at > ingested_at:
            if stats is not None:
                stats["actions_not_yet_known"] = stats.get("actions_not_yet_known", 0) + 1
            continue
        row = _symbol_change_row(change, ingested_at)
        incoming[_symbol_change_identity(row)] = row
    fields = ("old_symbol", "new_symbol", "old_cusip", "new_cusip", "process_date")
    added = 0
    for identity, row in incoming.items():
        revisions = _current(
            row,
            history.get(identity, []),
            ingested_at,
            lambda a, b: all(a[field] == b[field] for field in fields),
        )
        for revision in revisions:
            insert_row(conn, "symbol_changes", revision)
            added += 1
    return added


def _merger_row(merger: Merger, ingested_at: datetime) -> Row:
    return {
        "security_id": merger.security_id,
        "kind": merger.kind,
        "acquirer_security_id": merger.acquirer_security_id,
        "acquiree_symbol": merger.acquiree_symbol,
        "acquiree_cusip": merger.acquiree_cusip,
        "acquirer_symbol": merger.acquirer_symbol,
        "acquirer_cusip": merger.acquirer_cusip,
        "share_ratio": merger.share_ratio,
        "cash_per_share": merger.cash_per_share,
        "effective_date": merger.effective_date,
        "process_date": merger.process_date,
        "payable_date": merger.payable_date,
        "source_action_id": merger.source_action_id,
        "known_at": merger.known_at,
        "ingested_at": ingested_at,
        "source": merger.source,
        "provenance": "action",
    }


_MERGER_VALUES = (
    "kind",
    "acquirer_security_id",
    "acquiree_symbol",
    "acquiree_cusip",
    "acquirer_symbol",
    "acquirer_cusip",
    "share_ratio",
    "cash_per_share",
    "effective_date",
    "process_date",
    "payable_date",
)


def _same_merger(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return all(a[field] == b[field] for field in _MERGER_VALUES)


def _add_mergers(
    conn: duckdb.DuckDBPyConnection,
    mergers: Sequence[Merger],
    *,
    ingested_at: datetime,
    stats: dict[str, int] | None = None,
) -> int:
    """Write the newly knowable mergers and the revisions of their identity
    `(security_id, source_action_id)` (spec "Mergers", #1762); return the
    rows added.

    A first row keeps the stamp its record carries (the close after its
    `process_date`); a record whose stamp is after `ingested_at` is skipped
    and counted `actions_not_yet_known`, never clamped. A later row of a
    stored identity that differs in a value is a revision stamped at
    `ingested_at` (`_current`); a repeat adds nothing. Two ids of one deal
    (one acquiree, one `effective_date`) are both stored; the pairs of the
    securities written to are counted `merger_conflict` from the store, so a
    pair split over two runs counts as one that arrives together.
    """
    ids = sorted({merger.security_id for merger in mergers})
    if not ids:
        return 0
    cursor = conn.execute("SELECT * FROM mergers WHERE security_id IN (SELECT unnest(?))", [ids])
    names = [column[0] for column in cursor.description]
    history: dict[_Identity, list[Row]] = defaultdict(list)
    for values in cursor.fetchall():
        row = dict(zip(names, values, strict=True))
        history[(row["security_id"], row["source_action_id"])].append(row)
    for rows in history.values():
        rows.sort(key=lambda row: row["known_at"])
    incoming: dict[_Identity, list[Row]] = defaultdict(list)
    for merger in sorted(mergers, key=lambda m: m.known_at):
        if merger.known_at > ingested_at:
            if stats is not None:
                stats["actions_not_yet_known"] = stats.get("actions_not_yet_known", 0) + 1
            continue
        incoming[(merger.security_id, merger.source_action_id)].append(
            _merger_row(merger, ingested_at)
        )
    added = 0
    for identity, rows in incoming.items():
        past = list(history.get(identity, []))
        if not past:
            first = rows[0]
            insert_row(conn, "mergers", first)
            past.append(first)
            added += 1
        for revision in _current(rows[-1], past, ingested_at, _same_merger):
            insert_row(conn, "mergers", revision)
            added += 1
    if stats is not None:
        stats["mergers_stored"] = stats.get("mergers_stored", 0) + added
        pairs = conn.execute(
            """
            SELECT count(*) FROM (
                SELECT security_id, effective_date FROM (
                    SELECT security_id, source_action_id, effective_date FROM mergers
                    WHERE security_id IN (SELECT unnest(?))
                    QUALIFY row_number() OVER (
                        PARTITION BY security_id, source_action_id ORDER BY known_at DESC
                    ) = 1
                )
                GROUP BY security_id, effective_date
                HAVING count(*) > 1
            )
            """,
            [ids],
        ).fetchone()
        assert pairs is not None
        stats["merger_conflict"] = stats.get("merger_conflict", 0) + int(pairs[0])
    return added


def _count_merger_report(stats: dict[str, int], report: ActionsReport | None) -> None:
    """Add the merger parse's own counts (refused, unresolved, same-company,
    ambiguous stamps) to the run's `stats`; `report` is the source's
    `ActionsParse`, `None` when the source keeps none."""
    if report is None:
        return
    stats["merger_rows_refused"] = stats.get("merger_rows_refused", 0) + len(
        report.merger_rows_refused
    )
    stats["actions_unresolved"] = stats.get("actions_unresolved", 0) + len(report.unresolved)
    stats["merger_self"] = stats.get("merger_self", 0) + report.merger_self
    stats["merger_unordered"] = stats.get("merger_unordered", 0) + len(report.merger_unordered)


# --- writing only what changes an as-of read --------------------------------


def _add_rows(
    conn: duckdb.DuckDBPyConnection,
    table: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    ingested_at: datetime,
    current: bool,
    where: str = "",
    params: Sequence[Any] = (),
) -> int:
    """Insert each row of `rows` that changes an as-of read (module
    docstring); return how many were inserted.

    Every table's key starts with `security_id` and `_refiled` groups by it
    too, so the rule is decided per security and the stored history is loaded
    for `_ADD_ROWS_BATCH` securities at a time: peak memory follows one
    batch, not the whole table (#4028; the seed's final pass over every
    company grew to 22 GB). The rows written are those of one pass over all
    securities; only their insert order differs (a batch's refiled rows
    precede the next batch's per-key rows).
    """
    by_security: dict[Any, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        by_security[row["security_id"]].append(row)
    ids = sorted(by_security)
    added = 0
    for start in range(0, len(ids), _ADD_ROWS_BATCH):
        batch = ids[start : start + _ADD_ROWS_BATCH]
        batch_rows = [row for security_id in batch for row in by_security.pop(security_id)]
        added += _add_batch(
            conn,
            table,
            batch_rows,
            batch,
            ingested_at=ingested_at,
            current=current,
            where=where,
            params=params,
        )
    return added


#: Securities whose stored history `_add_rows` holds in memory at once (#4028).
_ADD_ROWS_BATCH = 100


def _add_batch(
    conn: duckdb.DuckDBPyConnection,
    table: str,
    rows: Sequence[Mapping[str, Any]],
    ids: list[Any],
    *,
    ingested_at: datetime,
    current: bool,
    where: str,
    params: Sequence[Any],
) -> int:
    """`_add_rows` for the securities `ids`: their `rows` against their stored rows."""
    key_cols, value_cols = _TABLES[table]

    def key(row: Mapping[str, Any]) -> tuple[Any, ...]:
        return tuple(row[c] for c in key_cols)

    def value(row: Mapping[str, Any], column: str) -> Any:
        return (
            row.get(column, _VALUE_DEFAULTS[column]) if column in _VALUE_DEFAULTS else row[column]
        )

    def same(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
        return all(value(a, c) == value(b, c) for c in value_cols)

    cursor = conn.execute(
        f"SELECT * FROM {table} WHERE security_id IN (SELECT unnest(?)) {where}", [ids, *params]
    )
    names = [d[0] for d in cursor.description]
    history: dict[tuple[Any, ...], list[Row]] = defaultdict(list)
    for values in cursor.fetchall():
        stored = dict(zip(names, values, strict=True))
        history[key(stored)].append(stored)
    for stored_rows in history.values():
        stored_rows.sort(key=lambda r: r["known_at"])

    incoming: dict[tuple[Any, ...], list[Mapping[str, Any]]] = defaultdict(list)
    for row in sorted(rows, key=lambda r: (key(r), r["known_at"])):
        incoming[key(row)].append(row)
    written: list[Row] = []
    for row_key, built in incoming.items():
        past = history[row_key]
        if current:  # the source's latest record per key is its value now
            new_rows = _current(built[-1], past, ingested_at, same)
        else:
            new_rows = _filed(built, past, ingested_at, same)
        for new in new_rows:
            if new["known_at"] > ingested_at:
                raise ValueError(
                    f"{table} {row_key}: known_at {new['known_at'].isoformat()} is after "
                    f"ingested_at {ingested_at.isoformat()}; it is not knowable yet"
                )
            insert_row(conn, table, new)
            written.append(new)
    if table == "facts":
        for new in _refiled(rows, history, written, ingested_at):
            insert_row(conn, table, new)
            written.append(new)
    return len(written)


def _refiled(
    rows: Sequence[Mapping[str, Any]],
    history: Mapping[tuple[Any, ...], Sequence[Mapping[str, Any]]],
    written: Sequence[Mapping[str, Any]],
    ingested_at: datetime,
) -> list[Row]:
    """The `facts` rows to re-insert so each stored filing accession's
    latest ingest is the builder's current date set for it (#258, owner
    option a; `store.asof.facts_as_of` serves only an accession's latest
    ingest, plan T11e).

    An accession is `(security_id, fact_name, class_member,
    filing_accession)`; the builder's rows for one are its **complete
    current snapshot** (the module's builders return full views), so a
    date the source no longer gives leaves later reads. After the per-key
    writes, an accession with stored rows whose latest ingest (its rows
    written this run if any, else its stored latest ingest) holds a
    different `(as_of_date, value)` set gets every builder pair not written
    this run re-inserted with `known_at` and `ingested_at` at `ingested_at`:
    the pair A in A -> B -> A, which the per-key writer skips because its
    key already holds that value. Stored rows are never rewritten, and the
    new rows are known only from this ingest, so no earlier as-of read
    changes.

    The store's key has no accession, and the per-key writer keeps each
    key's latest row equal to the builder's latest (by `known_at`) across
    accessions. So a pair whose key the builder's latest row gives another
    value (a newer filing's) is *shadowed*: it is left out of both sets and
    never re-inserted, which would make the two writers undo each other on
    every run. And a key already given a row at `ingested_at` this run (by
    the per-key writer or a newer filing's re-insert, newest stored
    acceptance first) is not stamped twice (`UNIQUE`); its accession is
    completed on a later run.
    """

    def key(row: Mapping[str, Any]) -> tuple[Any, ...]:
        return (row["security_id"], row["fact_name"], row["as_of_date"], row["class_member"])

    def accession(row: Mapping[str, Any]) -> tuple[Any, ...]:
        return (row["security_id"], row["fact_name"], row["class_member"], row["filing_accession"])

    def pair(row: Mapping[str, Any]) -> tuple[Any, ...]:
        return (row["as_of_date"], row["value"])

    by_time = sorted(rows, key=lambda r: r["known_at"])
    newest_value = {key(row): row["value"] for row in by_time}
    latest_built: dict[tuple[Any, ...], Mapping[str, Any]] = {}
    for row in by_time:
        if row["filing_accession"] is not None:
            latest_built[(*accession(row), row["as_of_date"])] = row
    built: dict[tuple[Any, ...], list[Mapping[str, Any]]] = defaultdict(list)
    for row in latest_built.values():
        built[accession(row)].append(row)
    stored: dict[tuple[Any, ...], list[Mapping[str, Any]]] = defaultdict(list)
    for stored_rows in history.values():
        for row in stored_rows:
            if row["filing_accession"] is not None:
                stored[accession(row)].append(row)
    this_run: dict[tuple[Any, ...], list[Mapping[str, Any]]] = defaultdict(list)
    for row in written:
        this_run[accession(row)].append(row)
    stamped = {key(row) for row in written if row["known_at"] == ingested_at}

    out: list[Row] = []
    newest_first = sorted(
        (group for group in built if stored[group]),
        key=lambda group: (max(row["known_at"] for row in stored[group]), group),
        reverse=True,
    )
    for group in newest_first:
        past = stored[group]
        shadowed = {
            row["as_of_date"] for row in built[group] if newest_value[key(row)] != row["value"]
        }
        target = [row for row in built[group] if row["as_of_date"] not in shadowed]
        if this_run[group]:
            latest: Sequence[Mapping[str, Any]] = this_run[group]
        else:
            last = max(row["ingested_at"] for row in past)
            latest = [row for row in past if row["ingested_at"] == last]
        now_served = {pair(row) for row in latest if row["as_of_date"] not in shadowed}
        if {pair(row) for row in target} == now_served:
            continue
        if ingested_at <= max(max(row["known_at"], row["ingested_at"]) for row in past):
            raise ValueError(f"facts {group}: revision at {ingested_at.isoformat()} is back-dated")
        done = {pair(row) for row in this_run[group]}
        for row in target:
            if pair(row) in done or key(row) in stamped:
                continue
            stamped.add(key(row))
            out.append({**row, "known_at": ingested_at, "ingested_at": ingested_at})
    return out


_Same = Callable[[Mapping[str, Any], Mapping[str, Any]], bool]


def _current(
    row: Mapping[str, Any], past: list[Row], ingested_at: datetime, same: _Same
) -> list[Row]:
    """The revision rule of `adapters.prices.revision_of`, over rows."""
    if not past:
        return [dict(row)]
    latest = past[-1]
    if same(row, latest):
        return []
    if ingested_at <= latest["known_at"]:
        raise ValueError(f"revision at {ingested_at.isoformat()} would be back-dated")
    revised = {**row, "known_at": ingested_at}
    if "announced_at" in latest:
        revised["announced_at"] = latest["announced_at"]
    return [revised]


def _filed(
    built: Sequence[Mapping[str, Any]], past: list[Row], ingested_at: datetime, same: _Same
) -> list[Row]:
    """The rows to add for one key, given the builder's rows for it
    (oldest first) and the stored ones.

    A builder row keeps its own `known_at` only if that is later than every
    stored row of the key and the view just before it differs: history
    already stored is never rewritten or back-dated. Then, if the latest
    row still differs from the builder's latest, one row with the builder's
    latest values is stamped at `ingested_at` (a restatement, a late filing
    behind a stored revision, or A -> B -> A). At most one row per key is
    stamped per run, so no two rows tie on a `known_at`, and a re-run over
    the same builder output adds nothing.
    """
    added: list[Row] = []
    newest = past[-1]["known_at"] if past else None
    for row in built:
        if newest is not None and row["known_at"] <= newest:
            continue
        view = (past + added)[-1] if past or added else None
        if view is None or not same(row, view):
            added.append(dict(row))
    final, latest = built[-1], (past + added)[-1]
    if not same(final, latest):
        if ingested_at <= latest["known_at"]:
            raise ValueError(f"revision at {ingested_at.isoformat()} would be back-dated")
        added.append({**final, "known_at": ingested_at, "ingested_at": ingested_at})
    return added


# --- the borrow-status snapshot (#1506, T171c; ADR 0021) --------------------

#: `ingestion_runs.mode` of a run row `import_assets` writes, one per applied
#: file; the daily snapshot's run row has `MODE`. Both are observations: the
#: latest observation is the newest `ok` `ASSETS_SOURCE` cursor of any mode.
ASSETS_IMPORT_MODE = "import"

#: The files `--import-dir` reads and the daily keep writes: the scratch
#: recorder's name, `assets-<fetch_finished_utc %Y%m%dT%H%M%SZ>.json.gz`.
ASSETS_FILE_GLOB = "assets-*.json.gz"

#: The keys of one recorded or kept assets file (the recorder's shape).
_ASSETS_FILE_KEYS: tuple[str, ...] = (
    "fetch_started_utc",
    "fetch_finished_utc",
    "endpoint",
    "assets",
)

#: `borrow_status`' columns, in schema order (the bulk insert's frame).
_BORROW_COLUMNS: tuple[str, ...] = (
    "asset_id",
    "symbol",
    "exchange",
    "status",
    "tradable",
    "marginable",
    "shortable",
    "easy_to_borrow",
    "borrow_status",
    "fractionable",
    "present",
    "known_at",
    "ingested_at",
    "source",
    "provenance",
)

#: The `borrow_status` row's `source` and `provenance` (spec "Borrow status:
#: the table": a current-only endpoint, `known_at` = fetch time).
_BORROW_SOURCE = "alpaca"
_BORROW_PROVENANCE = "snapshot"


class SnapshotClockError(ValueError):
    """A snapshot whose clocks cannot stamp it: a fetch that finished before
    it started, a naive reading, or a fetch time after the run's clock (not
    yet known). Refused and counted, never clamped (spec "Borrow status: the
    stamp")."""


def _snapshot_clocks(started: object, finished: object) -> tuple[datetime, datetime]:
    """The two readings as tz-aware UTC, or `SnapshotClockError`: a naive or
    non-datetime reading, or `finished` before `started`."""
    readings: list[datetime] = []
    for name, value in (("fetch_started_utc", started), ("fetch_finished_utc", finished)):
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise SnapshotClockError(f"{name} must be a tz-aware datetime, got {value!r}")
        readings.append(ensure_tz_aware_utc(value, field_name=name))
    if readings[1] < readings[0]:
        raise SnapshotClockError(
            f"fetch_finished_utc {readings[1].isoformat()} is before fetch_started_utc "
            f"{readings[0].isoformat()}: refused, never clamped"
        )
    return readings[0], readings[1]


def latest_assets_observation(conn: duckdb.DuckDBPyConnection) -> datetime | None:
    """The newest `ok` `ASSETS_SOURCE` run cursor (the latest observation,
    spec "rows record change"), or `None` when no snapshot was recorded. Never
    the table's `MAX(known_at)`, which on a quiet day lags the last snapshot.
    The cursor is compared as a timestamp, as `store.asof` reads it."""
    row = conn.execute(
        "SELECT max(TRY_CAST(chunk_cursor AS TIMESTAMPTZ)) FROM ingestion_runs "
        "WHERE source = ? AND status = ?",
        [ASSETS_SOURCE, OK],
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return ensure_tz_aware_utc(row[0], field_name="observation")


def _latest_borrow_rows(conn: duckdb.DuckDBPyConnection) -> dict[str, BorrowStatus]:
    """The latest stored row per `asset_id` (vanished rows included), as
    `snapshot_rows` diffs against."""
    stored = conn.execute(
        f"SELECT {', '.join(_BORROW_COLUMNS[:12])} FROM borrow_status "
        "QUALIFY row_number() OVER (PARTITION BY asset_id ORDER BY known_at DESC) = 1"
    ).fetchall()
    latest: dict[str, BorrowStatus] = {}
    for row in stored:
        values = dict(zip(_BORROW_COLUMNS[:12], row, strict=True))
        latest[values["asset_id"]] = BorrowStatus(**values, fetched_at=values["known_at"])
    return latest


def _insert_borrow_rows(
    conn: duckdb.DuckDBPyConnection, rows: Sequence[BorrowStatus], ingested_at: datetime
) -> None:
    """Insert `rows` into `borrow_status` in one statement, each stamped
    `ingested_at`, `source = alpaca`, `provenance = snapshot`."""
    if not rows:
        return
    records = [
        {
            **{column: getattr(row, column) for column in _BORROW_COLUMNS[:12]},
            "ingested_at": ingested_at,
            "source": _BORROW_SOURCE,
            "provenance": _BORROW_PROVENANCE,
        }
        for row in rows
    ]
    frame = pa.table({column: [record[column] for record in records] for column in _BORROW_COLUMNS})
    for column in ("known_at", "ingested_at"):
        kind = frame.schema.field(column).type
        if not pa.types.is_timestamp(kind) or kind.tz is None:
            raise TypeError(f"borrow_status.{column} must be tz-aware timestamps, got {kind}")
    conn.register("_borrow_rows", frame)
    try:
        conn.execute("INSERT INTO borrow_status BY NAME SELECT * FROM _borrow_rows")
    finally:
        conn.unregister("_borrow_rows")


def _write_snapshot(
    conn: duckdb.DuckDBPyConnection,
    payload: Sequence[Mapping[str, object]],
    fetched_at: datetime,
    ingested_at: datetime,
    settings: Settings,
) -> tuple[int, str]:
    """Diff one snapshot against the store and write its rows (spec "rows
    record change"); returns the rows written and the run message's counts.

    Refuses, before any write: a fetch time after `ingested_at` (not yet
    known: `known_at <= ingested_at` must hold), a fetch time at or before
    the latest observation (an older state would read as the latest), and,
    through `snapshot_rows`, a repeated `asset_id`, a fetch time not after a
    stored row and a vanished share over `borrow.max_vanished_share`.
    """
    if fetched_at > ingested_at:
        raise SnapshotClockError(
            f"fetch time {fetched_at.isoformat()} is after the run's clock "
            f"{ingested_at.isoformat()}: not yet known, refused"
        )
    observed = latest_assets_observation(conn)
    if observed is not None and fetched_at <= observed:
        raise SnapshotOrderError(
            f"fetch time {fetched_at.isoformat()} is at or before the latest observation "
            f"{observed.isoformat()}: an older state would read as the latest, refused"
        )
    snapshot = parse_assets(payload, fetched_at)
    latest = _latest_borrow_rows(conn)
    rows = snapshot_rows(
        latest,
        snapshot.assets,
        fetched_at,
        max_vanished_share=settings.borrow.max_vanished_share,
    )
    _insert_borrow_rows(conn, rows, ingested_at)
    new = sum(row.present and row.asset_id not in latest for row in rows)
    vanished = sum(not row.present for row in rows)
    message = (
        f"borrow_assets={snapshot.total}; borrow_us_equity={snapshot.us_equity}; "
        f"borrow_new={new}; borrow_changed={len(rows) - new - vanished}; "
        f"borrow_vanished={vanished}; borrow_other_class={snapshot.other_class}"
    )
    return len(rows), message


def keep_assets(raw_dir: str, fetched: AssetsFetch) -> Path:
    """Write `fetched` under `raw_dir` in the recorder's file shape (gzipped
    JSON with both clock readings, the endpoint and the raw list), named by
    its finish time, through a temporary file renamed into place, so an
    interrupted write leaves no file `--import-dir` would read."""
    started, finished = _snapshot_clocks(fetched.fetch_started_utc, fetched.fetch_finished_utc)
    directory = Path(raw_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"assets-{finished:%Y%m%dT%H%M%SZ}.json.gz"
    partial = directory / f".{path.name}.{uuid.uuid4().hex}.partial"
    document = {
        "fetch_started_utc": started.isoformat(),
        "fetch_finished_utc": finished.isoformat(),
        "endpoint": ASSETS_ENDPOINT,
        "assets": fetched.assets,
    }
    try:
        with gzip.open(partial, "wt", encoding="utf-8") as handle:
            json.dump(document, handle)
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)
    return path


def _ingest_assets(
    settings: Settings,
    fetch: Callable[[], AssetsFetch],
    now: datetime,
    clock: Callable[[], datetime],
    dry_run: bool,
) -> SourceRun:
    """One daily snapshot: one request (`fetch`, before the write lock), one
    transaction with the diff's rows and one run row (cursor = the fetch
    time), then, once committed `ok` and not a dry run, the raw keep under
    `borrow.raw_dir` unless that is empty. `ingested_at` is the run's clock
    read **after** the response, so `known_at <= ingested_at` holds by
    construction (spec "the stamp"). A failed request or a refusal writes
    only its failed run row and keeps no file."""
    state: dict[str, AssetsFetch] = {}

    def prepare() -> None:
        fetched = fetch()
        _snapshot_clocks(fetched.fetch_started_utc, fetched.fetch_finished_utc)
        state["fetched"] = fetched

    def work(conn: duckdb.DuckDBPyConnection, _run_id: str) -> tuple[int, str]:
        fetched = state["fetched"]
        _, finished = _snapshot_clocks(fetched.fetch_started_utc, fetched.fetch_finished_utc)
        ingested_at = ensure_tz_aware_utc(clock(), field_name="clock()")
        return _write_snapshot(conn, fetched.assets, finished, ingested_at, settings)

    def cursor() -> str:
        fetched = state.get("fetched")
        if fetched is None:
            return ""
        return ensure_tz_aware_utc(fetched.fetch_finished_utc, field_name="fetch").isoformat()

    def keep() -> None:
        # Only a committed `ok` snapshot is kept (`_run_source`'s after-commit
        # hook): a refused payload is never archived for a later import to trip
        # on, and a failed keep is noted in the result, never the stored rows.
        if settings.borrow.raw_dir:
            keep_assets(settings.borrow.raw_dir, state["fetched"])

    return _run_source(
        ASSETS_SOURCE,
        work,
        settings,
        now,
        clock,
        cursor,
        dry_run,
        prepare=prepare,
        after_commit=keep,
    )


def ingest_assets(
    settings: Settings,
    assets: Callable[[], AssetsFetch],
    *,
    clock: Callable[[], datetime] = utc_now,
    dry_run: bool = False,
) -> IngestResult:
    """`ingest --source alpaca_assets`: one daily snapshot (`_ingest_assets`),
    whatever `borrow.enabled` says; `assets` makes the one request."""
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    return IngestResult((_ingest_assets(settings, assets, now, clock, dry_run),))


@dataclass(frozen=True)
class AssetsFile:
    """One recorded assets file's header, checked: its path and the two
    clock readings (the payload is read again when the file is applied, so
    a long directory is never held in memory at once)."""

    path: Path
    fetch_started_utc: datetime
    fetch_finished_utc: datetime


def _read_assets_file(path: Path) -> dict[str, Any]:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        document = json.load(handle)
    if not isinstance(document, dict):
        raise ValueError(f"expected a JSON object, got {type(document).__name__}")
    missing = [key for key in _ASSETS_FILE_KEYS if key not in document]
    if missing:
        raise ValueError(f"missing key(s) {', '.join(missing)}")
    if not isinstance(document["assets"], list):
        raise ValueError("assets is not a list")
    endpoint = document["endpoint"]
    if not isinstance(endpoint, str) or not endpoint.endswith(ASSETS_REQUEST):
        raise ValueError(f"endpoint {endpoint!r} is not an unfiltered {ASSETS_REQUEST}")
    return document


def _parse_instant(value: object, name: str) -> datetime:
    if not isinstance(value, str):
        raise SnapshotClockError(f"{name} must be an ISO-8601 string, got {value!r}")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise SnapshotClockError(f"{name} is not ISO-8601: {value!r}") from None


def scan_assets_dir(
    directory: Path, now: datetime, settings: Settings
) -> tuple[list[AssetsFile], list[tuple[str, str]]]:
    """Every `ASSETS_FILE_GLOB` file in `directory`, checked and in ascending
    `fetch_finished_utc` (then name), and the refused ones as `(name,
    reason)`: unreadable or not the recorder's shape, a naive or reversed
    clock pair, or a fetch time after `now`, the import run's clock."""
    if not directory.is_dir():
        raise NotADirectoryError(f"{directory} is not a directory")
    found: list[AssetsFile] = []
    refused: list[tuple[str, str]] = []
    for path in sorted(directory.glob(ASSETS_FILE_GLOB)):
        if not path.is_file():
            continue
        try:
            document = _read_assets_file(path)
            started, finished = _snapshot_clocks(
                _parse_instant(document["fetch_started_utc"], "fetch_started_utc"),
                _parse_instant(document["fetch_finished_utc"], "fetch_finished_utc"),
            )
            if finished > now:
                raise SnapshotClockError(
                    f"fetch_finished_utc {finished.isoformat()} is after the run's clock "
                    f"{now.isoformat()}: not yet known"
                )
        except (OSError, EOFError, ValueError) as exc:  # JSON, gzip and clock errors
            refused.append((path.name, _clean(f"{type(exc).__name__}: {exc}", settings)))
            continue
        found.append(AssetsFile(path, started, finished))
    found.sort(key=lambda item: (item.fetch_finished_utc, item.path.name))
    return found, refused


@dataclass(frozen=True)
class AssetsImport:
    """What `import_assets` did: one run per applied file (each `ok`, or the
    `failed`/`locked` one that stopped the import), the files skipped as at
    or before the latest observation, and the files refused with why."""

    runs: tuple[SourceRun, ...]
    skipped: tuple[str, ...]
    refused: tuple[tuple[str, str], ...]

    @property
    def ok(self) -> bool:
        """True when every run is `ok` and no file was refused."""
        return all(run.status == OK for run in self.runs) and not self.refused

    @property
    def exit_code(self) -> int:
        """0 when `ok`, else 1: a refused file is the owner's to look at."""
        return 0 if self.ok else 1


def import_assets(
    settings: Settings,
    directory: Path,
    *,
    clock: Callable[[], datetime] = utc_now,
    dry_run: bool = False,
) -> AssetsImport:
    """Apply the recorder's assets files in `directory` as snapshots (spec
    "source, ingest and import"), with no request.

    Files are taken in ascending `fetch_finished_utc`; each is stamped at its
    own `fetch_finished_utc` (`ingested_at` = the clock when it is applied)
    through the daily path's parser, guard and diff, and writes one `ok` run
    row (mode `ASSETS_IMPORT_MODE`, cursor = its fetch time) in a transaction
    of its own. A file at or before the latest observation is skipped and
    counted, so a re-run adds nothing and a file recorded before a later
    daily run never overwrites it. A refused file (`scan_assets_dir`) is
    counted and the rest still apply. A file that fails to apply (the
    truncation guard, a malformed asset) gets a failed run row and stops the
    import; the files before it stay committed. A dry run applies every file
    in one transaction, rolled back, so its counts are what a real import
    would write, and writes no run row.
    """
    now = ensure_tz_aware_utc(clock(), field_name="clock()")
    files, refused = scan_assets_dir(directory, now, settings)
    runs: list[SourceRun] = []
    skipped: list[str] = []

    def apply(conn: duckdb.DuckDBPyConnection, item: AssetsFile) -> SourceRun | None:
        observed = latest_assets_observation(conn)
        if observed is not None and item.fetch_finished_utc <= observed:
            skipped.append(item.path.name)
            return None
        started = ensure_tz_aware_utc(clock(), field_name="clock()")
        rows, counts = _write_snapshot(
            conn,
            _read_assets_file(item.path)["assets"],
            item.fetch_finished_utc,
            started,
            settings,
        )
        run = SourceRun(
            ASSETS_SOURCE,
            OK,
            rows,
            item.fetch_finished_utc.isoformat(),
            _clean(f"{item.path.name}: {counts}", settings),
        )
        _write_run(conn, uuid.uuid4().hex, started, clock(), run, ASSETS_IMPORT_MODE)
        return run

    current: AssetsFile | None = None
    dry: list[SourceRun] = []
    try:
        if dry_run:
            with open_for_write(settings) as conn:
                init_schema(conn)
                for current in files:
                    if (run := apply(conn, current)) is not None:
                        dry.append(run)
                raise _DryRun(0, "")
        for current in files:
            with open_for_write(settings) as conn:
                init_schema(conn)
                run = apply(conn, current)
            if run is not None:
                runs.append(run)
    except _DryRun:
        pass
    except StoreLockedError as exc:
        runs.append(SourceRun(ASSETS_SOURCE, LOCKED, 0, "", str(exc)))
    except Exception as exc:  # one file failed to apply: its run row, then stop
        cursor = "" if current is None else current.fetch_finished_utc.isoformat()
        name = "" if current is None else f"{current.path.name}: "
        message = _with_frames(f"{name}{type(exc).__name__}: {exc}", exc, settings)
        failed = SourceRun(ASSETS_SOURCE, FAILED, 0, cursor, _clean(message, settings))
        if not dry_run:  # a dry run keeps the counts before the failure (below)
            failed = _record_only(
                settings, uuid.uuid4().hex, now, clock, failed, ASSETS_IMPORT_MODE
            )
        runs.append(failed)
    if dry_run:
        runs = [
            SourceRun(r.source, r.status, r.rows_added, r.chunk_cursor, f"dry run: {r.message}")
            for r in dry
        ] + runs
    return AssetsImport(tuple(runs), tuple(skipped), tuple(refused))
