"""The EDGAR `FilingSource` (spec req 6, plan T11b; T11c adds FSN fetch and
parse; T11d serves `cover_pages`/`filing_headers` from it; T11e adds
`facts`; T11f adds `delistings`; T11h adds the failure policy).

Every fetch goes through `edgar_raw` (throttle, retry, `User-Agent`) and
every payload through the `edgar` parsers; this module decides what to
fetch, what to keep and what to cache under `edgar.cache_dir`.

**Scale.** The full index lists about a million filers over 1993 onward, so
`filing_index` keeps only issuer CIKs: those with at least one
`master.issuer_forms` row other than a Form 25 or 25-NSE, or named as the
subject (not the filer) of a Form 25 or 25-NSE, so a company seen only
through its delisting is not lost. It keeps all their rows (classification
reads the other forms) and counts the other filers on `.skipped_filers`.
The exchange's own copy of a 25-NSE is dropped; a Form 25, which the issuer
files itself, stays under every CIK that lists it. The quarterly indexes
are read twice (issuers first, then their rows), so no more than one
quarter's full text is parsed at a time.

**Caches.** A quarter's raw `form.idx` is cached, gzipped, only when fetched
`edgar.index_settle_days` or more after its Eastern-time end; younger
quarters are re-fetched by a new source instance. The full stamped index is
kept once per source instance. Acceptance times are cached per CIK,
one reduced record per accession, under a directory named by
`PARSER_VERSION`, so a parser fix re-stamps. A cache file that does not
decode (truncated, older version) is ignored and re-fetched. Every write
goes through a temp file and `os.replace`. The per-CIK facts and statement
caches each get a key sidecar `<cik>.json.key` (#3032) holding the file's
`version`, `cik` and `key` and the size, mtime and inode it was written
with, so the nightly completeness probe reads the key without parsing the
payload; a sidecar that does not match the file on disk is ignored and the
file is parsed in full (fail-closed: a truncated file never reads as keyed).

**Stamps layout and `items` (T164c, #1358).** A stamps record carries the
payload's 8-K `items` string as a fifth element under `STAMPS_LAYOUT`, a
constant separate from `PARSER_VERSION` (which also keys the facts and
statement caches, so a bump there would re-stamp every CIK). A file in the
old four-element layout is read as it is, `items` unknown (`None`) for its
accessions, and rewritten in the new layout only when the CIK is next
stamped, every existing record (`form`, document, iXBRL flag,
`accepted_at`, every `None` sentinel) written back byte-identical. A new
stamp carries `items` whatever `edgar.filing_events_enabled` says. The only
thing that fills an old accession's `items` is the **refresh**, run by
`filing_events(cik)` (asked only while the switch is on): it re-reads the
CIK's submissions once (the cached `submissions.zip` under `reuse_cached`,
otherwise the per-CIK API), writes `items` for accessions already stamped
and touches nothing else, stamps nothing, and sets the file's
`items_refreshed` flag, the once-per-CIK marker (a file migrated by the
stamping path keeps it `false`, so it is still refreshed once; a file
written for a CIK with no earlier file starts `true`). An accession still
without `items` after the refresh is terminal and counted.

**Stamping.** A row's `known_at` is its SEC acceptance instant from the
submissions payloads, never its index filing date. Accessions not in the
cache are stamped per CIK (older pages fetched only while accessions remain
unstamped). Only with `edgar.bulk_stamps_enabled` on (default off, #1382:
the zip's `acceptanceDateTime` is moved by New York's UTC offset, early for
many CIKs, so a zip stamp can be a look-ahead) are they stamped from one
`submissions.zip` download when they belong to more than
`edgar.bulk_stamp_threshold_ciks` CIKs; the zip is rebuilt about 03:00 ET,
so after a bulk pass the CIKs still unstamped get the per-CIK fetch. The
items refresh (above) reads the zip under `reuse_cached` but writes `items`
only, never an `accepted_at`. A row still unstamped is excluded and reported on
`.unstamped_filings`; it is cached as unstampable (and not re-fetched) only
when a per-CIK fetch made `edgar.unstampable_retry_days` or more after its
quarter settled still lacked it (#2865: SEC can serve a stamp after the
settle).
With `edgar.stamp_sgml_check` on (default, #1494: from 2026-10 the per-CIK
API has served `acceptanceDateTime` moved late by New York's UTC offset), a
CIK's new per-CIK stamps are cached only once the newest one matches its SGML
header's `ACCEPTANCE-DATETIME`; on a mismatch each takes its own header's
acceptance, or stays unstamped this run when that header does not read
(`_sgml_checked`).

**Filing-name listings (T184b, #1597).** `filename_listings(cik)`, behind
`edgar.filename_listings` (off: `[]`, no request, no cache file), reads a
filing's own file names for the years before any cover page tags a
listing: per 10-K in the window one `index.json` and, when it names an
instance, one primary-document read streamed up to
`edgar.filename_document_max_bytes` (or the 12(b) table); the first
cover-page filing's index for its prefix; and each cached Form 25's index
for its exhibit ticker. Only the extract (name, 12(b) class/exchange pairs)
is kept, in `filename/v1/<cik>.json` keyed by accession; a document is
never written to disk. A failed fetch goes through `_guarded` (counted, no
cache entry, asked again next run). The counts are the `.filename_*`
attributes. `FSN_VERSION` is unchanged: an FSN entry with no `symbol_only`
field is counted on `.filename_fsn_no_symbol_only`, never read as "no tag".

**Cover pages and headers (T11d).** `cover_pages` and `filing_headers` serve
the FSN caches T11c built, each row re-stamped at read time from
`_load_stamps(cik)`, never from FSN's own dates or a document's own
`ACCEPTANCE-DATETIME`. What FSN does not (yet) hold is covered per
document: a cover-page accession gets one iXBRL parse when it is inline
XBRL, its base form is in `edgar.cover_page_forms` and it was accepted on
or after the lag window's start (the first day of the newest cached FSN
period); an older such accession absent from FSN is not fetched and is
counted on `.fsn_missing`, unless its FSN extraction itself failed (that
is T11h's `.failed_filings` to count). A header gets a ranged
`filing_sgml_header` fetch when its accession is absent from FSN and
either its base form is a registration form (`S-1`, `F-1`, `10-12B`)
accepted on or after `edgar.header_start_year`, or it is accepted inside
the lag window (periodic forms and 8-K); an FSN header with a blank SIC
inside the lag window also gets one, so a de-SPAC's new SIC still
arrives with its 8-K. Each per-document result is cached by accession,
its stamp stripped, under its own version constant (`COVER_VERSION`,
`HEADER_VERSION`): a cached entry always wins over FSN for its accession,
until the version bumps or the cache is cleared. A cover parse's skipped
listings (no title or exchange, #609) are written to its cache entry and
counted on `.cover_incomplete_listings` when it is parsed, never on a cache
hit (#612), as FSN's are on `.fsn_incomplete_listings` when extracted.
Under `edgar.exchange_axis_listings` (#1541) both parsers also read
listings tagged by `dei:EntityListingsExchangeAxis`; a member naming another
exchange than the listing's value is counted the same way, on
`.cover_exchange_axis_mismatch` and `.fsn_exchange_axis_mismatch`. The
switch does not change `FSN_VERSION` or `COVER_VERSION`: cached entries
are re-derived only when the release bumps them (T181).

**Facts (T11e).** `facts` joins two sources, both stamped at read time from
`_load_stamps(cik)`: company facts (`companyfacts.zip` above the stamping
threshold, the per-CIK API below it; parsed facts cached per CIK under
`PARSER_VERSION` and the CIK's latest stamped cover-form accession, so a
10-K/A invalidates and an 8-K does not) and the per-class shares of the
CIK's cover pages, walked with exactly `cover_pages`'s precedence. An FSN
share is dated by the company-facts `end` of its accession when there is
one, else `min(ddate, acceptance date in New York)`, because FSN's `ddate`
is a rounded month end (owner decision 2026-09-26, #242); a per-document
record keeps its cover date. Records are de-duplicated across sources on
(accession, fact name, class member), the winner keeping its own dates; two
sources disagreeing on a value, or a NaN or infinite value from any source
(#749), is a collision (T11h's policy, below). FSN
holds 4 decimal places, so a value agrees with FSN's when it is within half
a unit of the 4th place (#610 X1). A company-facts date after acceptance is
capped at the Eastern acceptance date; when that cap makes it collide with a
different value the filing reports for that date, the after-acceptance value
is dropped and counted on `.facts_capped_dropped` (#610 X2, owner
2026-10-02); with no value dated on or before acceptance it stays a
collision. The
store's `facts_as_of` serves one row per (security, fact name, class,
accession), the latest ingested, so a re-dated share never appears twice.
A company-facts 404, or a CIK the bulk zip has no file for, is not a filing
failure (many issuers have no XBRL facts): counted on `.facts_missing`, its
empty result cached the same way as a real payload. A bulk member that is an
empty object (SEC ships `{}` members, #566) is treated as absent from the
zip, counted on `.facts_bulk_empty` (`.submissions_bulk_empty` for
`submissions.zip`, where an empty older page is likewise absent). A
per-CIK companyfacts API answer of 200 `{}` (SEC's answer for those same
CIKs, #576) is SEC's "no facts", handled exactly like a 404 and also counted
on `.facts_api_empty`. A payload that carries `facts` but no `cik` (#599:
SEC serves this shape for a handful of CIKs, identically from the zip and
the API) is identified by the CIK it was requested under (the zip member
name, or the API URL), counted on `.facts_bulk_keyless`/`.facts_api_keyless`,
and its facts carry that CIK; a `cik` that is present but differs still
raises from the API and is recorded for the input-validation gate from the
zip (#578, below). A per-CIK submissions API answer of 200 `{}` (a CIK payload or an
older page) lists nothing: the rows it would stamp stay unstamped this run
and are never cached as unstampable for it, counted on
`.submissions_api_empty`. Any other malformed payload still fails the source
(the gate's list, for a zip member).

**Statement facts (T77a, #660).** Behind `edgar.statement_facts_enabled`
(off: no call, no request, no cache). `statement_facts(cik)` reads the same
company-facts payload as `facts`: a `facts` call that reads the payload
fills the statement cache from it too, while a `statement_facts` call that
reads it fills only its own (it does not know the share names asked for),
so the payload is read once per CIK per run when `facts` is asked first,
as the ingest's fetch pass asks. A payload `parse_company_facts` refuses is
recorded once and is absent for both caches. The parsed cache
`statement_facts/v{STATEMENT_VERSION}/<cik>.json` holds the entries
`parse_statement_facts` yields with no stamps (unfiltered, unstamped) and
the conflicts, keyed by the CIK's latest stamped cover-form accession (the
accession a trailing payload reached, so the next run re-parses it) and a
digest of `edgar.statement_tags`, `statement_units` and, when set,
`statement_fact_units`. Every read stamps
from `_load_stamps`: an accession with no record is emitted with
`accepted_at = None`, form `""`; one whose form is outside
`edgar.statement_forms` is dropped; one settled unstampable is dropped and
its entries counted on `.statement_unstampable`; a stamped entry ending
after the acceptance date (New York) is dropped (the parser's malformed
rule, applied once the stamp is known); `comparative` is recomputed over
what is kept; the co-registrant filters of `_company_facts` apply. The
first call per CIK per instance counts `.statement_conflicts`,
`.statement_unstampable` and, on `.statement_malformed`, the kept-form
records and conflicts that end after their acceptance date (so a late
stamp's drops are counted, #1060), and lists the conflicts once on
`.statement_conflict_keys` -- each read restoring what that CIK lists, so a
conflict a same-run refresh resolves leaves the list and the keys the ingest
reads are the final read's, never the union of the run's reads (#1566); a
parse counts `.statement_non_usd`, the
stamp-free malformed entries on `.statement_malformed` (a non-finite value,
a start on or after the end) and `.statement_none` (a payload carrying
none of the configured tags), so a cross-run cache hit adds zero to those
parse counts. The parse counts skip the co-registrant accessions the read
filters drop (as known when parsed) and the stamped forms outside
`edgar.statement_forms` (#1060).

When a later stamp becomes visible in the same run, a previously filled
statement cache is refreshed for that accession. `statement_payload_trails`
counts served shares accessions newer than the company-facts payload reached;
the next run retries that CIK. `statement_no_parsed_rows` counts configured
statement-form shares accessions the payload reached but whose statement read
yields no parsed row. Both update on each read so a late refresh removes an
earlier gap.
Later calls in the run are cache-file reads, never requests, and add
nothing to the counts. Conflicts are never `_record_failure`d. With
`reuse_cached` the bulk path is forced from the cached `companyfacts.zip`
with no request for it; stale statement caches count toward
`edgar.bulk_stamp_threshold_ciks` only while the switch is on.

**Failure policy (T11h, owner decision (2); #610).** A per-document
fetch/parse that raises `ValueError` (a malformed document, a fact
collision) or meets a 404/410 for the document or header itself is skipped,
not raised: `_guarded` records it in `failed_filings.json` (keyed by
`FAILURES_VERSION`) with a count of consecutive Eastern days it has failed
identically and its message (redacted, capped at `ingest.max_message_chars`;
#610 P4). The count advances at most once per Eastern day, by
`record_failures()` (the `after_commit` hook `ingest.py`/`backfill.py` call
after a committed `ok`, non-dry-run EDGAR chunk) or by
`record_failed_check()` (which `ingest._prefetch` calls when
`check_failures()` raised on a non-dry run; #610 policy 2), so failures are
recorded, quarantined and accepted even when no run can commit. An
accession failing identically `edgar.max_filing_failures` days running is
quarantined: no further request until its entry is deleted or
`FAILURES_VERSION` changes. An FSN accession whose rows failed extraction is
recorded, with its message, in its period's manifest instead
(`fsn/v{FSN_VERSION}/manifests/<period>.json`, `accessions_failed`), counted
on `.failed_filings`, never quarantined, and retried only when
`FSN_VERSION` changes. Messages are stored from #616 on: an entry recorded
before it carries none until the accession fails again (a quarantined one
never does until un-quarantined), and an FSN manifest extracted before it
none until `FSN_VERSION` changes; nothing backfills them (#629).

`check_failures()` (called by `ingest.py`'s `_prefetch`, before the lock)
raises `FilingFailuresError` when (1) the uncommitted FSN periods' failure
share, or (2) the run's per-document failure share, clears both
`edgar.min_failed_filings` and `edgar.max_failed_filing_share`, or (3) one
(error class, base form) pair has at least `edgar.min_failed_filings`
distinct non-`accepted` accessions across `failed_filings.json` and this
run's failures. The per-document denominator is every per-document
accession the run fetched or read from its per-document cache (#610 policy
1; a co-registrant's cached copy included) plus the quarantined accessions
it skipped, each of which counts as a failure unless `accepted`: quarantine
alone never excuses a failure. FSN failures are judged by rule (1)
only, never pooled into rule (3) (#610 policy 3). A fact collision withholds
only the collided (accession, fact name, class member) key, recorded under
the accession's base form, counting toward rule (3) only, never rule (2).

**Accepting a failure (the owner, by hand).** Set `"accepted": true` on its
entry and leave every other field as it is:

- a per-document failure: the accession's entry under `"entries"` in
  `edgar.cache_dir/failed_filings.json`. `accepted` holds only while the
  accession keeps failing with the same `error_class` and `message_hash`; a
  different failure resets it to `false` and is judged again. An accepted
  entry leaves the numerators of rules (2) and (3); it still counts toward
  quarantine, and a quarantined accession is excused only by `accepted`.
- an FSN failure: the accession's object in `accessions_failed` of its
  period's manifest. It leaves rule (1); it is re-judged only when
  `FSN_VERSION` changes (the period is re-extracted).

The file must stay valid JSON: one that does not load fails the run loudly,
never silently lifting an acceptance (#275).

**Input validation (#578).** `.validation_failures` collects the fetch pass's
parse failures (`edgar_validation`) for `ingest._prefetch`'s gate, which
fails the run before any store write and lists them all in
`edgar.cache_dir/validation/`. Recorded (part 2), each then absent
for the rest of the pass: a quarter's `form.idx` (its rows skipped), a
`submissions.zip` member or older page (the CIK left unstamped, no per-CIK
top-up), a `companyfacts.zip` member (no company facts for the CIK, nothing
cached, no API call) and an FSN period whose extraction or parse fails
whole (no manifest, so the next run extracts it again). Part 3: a per-CIK
submissions API payload or older page (lists nothing, like SEC's `{}`) and
a per-CIK companyfacts API payload (no company facts, nothing cached). A
per-accession FSN failure and every per-document failure (cover page, SGML
header, delisting notice) stay with the failure policy above, one policy
(owner option (a) on #808): `check_failures` fails the run only where its
rules fire, and its message lists the run's unaccepted per-document
failures, bounded, naming a file under `edgar.cache_dir/validation/` that
holds the full list whenever the check fails with them, dry run or not
(#884).
"""

from __future__ import annotations

import contextlib
import contextvars
import enum
import fcntl
import gzip
import hashlib
import itertools
import json
import math
import os
import re
import shutil
import threading
import zipfile
import zlib
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, Literal, TypeVar, cast
from zoneinfo import ZoneInfo

import duckdb
import httpx

from tradepartner.adapters import edgar_raw
from tradepartner.adapters.accession_rows import (
    AccessionRow,
    first_per_accession,
    issuer_delistings,
)
from tradepartner.adapters.daily_index import (
    DailyIndexFile,
    daily_files_to_read,
    parse_daily_body,
)
from tradepartner.adapters.edgar import (
    HTML_DELISTING_FORMS,
    SEC_FORMS_PARSER_VERSION,
    CoverPageParse,
    FilingParties,
    Form25Evidence,
    FsnFiling,
    FsnShare,
    SgmlNoAcceptanceError,
    SgmlTruncatedError,
    StatementConflict,
    StatementFactsParse,
    UnstampedFiling,
    acceptance_times,
    cover_12b_exchanges,
    duration_class,
    form25_exhibit_ticker,
    instance_prefix,
    parse_8a_exchange_transfer,
    parse_company_facts,
    parse_company_tickers,
    parse_cover_page,
    parse_delisting,
    parse_delisting_html,
    parse_filing_index,
    parse_form4,
    parse_form25_evidence,
    parse_fsn,
    parse_schedule_13d_xml,
    parse_sgml_13d_parties,
    parse_sgml_header,
    parse_statement_facts,
    sgml_acceptance,
)
from tradepartner.adapters.edgar_validation import PARSE_ERRORS, ValidationFailures
from tradepartner.adapters.filings import (
    CompanySnapshotEntry,
    CoverListing,
    CoverPage,
    DelistingFiling,
    ExchangeTransferRegistration,
    FactRecord,
    FilenameListing,
    FilingEvent,
    FilingHeader,
    FilingIndexEntry,
    FilingSource,
    IncrementalIndexResult,
    IncrementalIndexState,
    PendingIndexRow,
    SecFormFiling,
    StatementFactRecord,
)
from tradepartner.adapters.form4_route import Quarter as IndexQuarter
from tradepartner.adapters.index_reconcile import FileRow, StoredRow, reconcile_quarter
from tradepartner.calendar import is_session, next_session
from tradepartner.config import Settings, clean_message
from tradepartner.health import EDGAR_FILING_DATE_CUTOFF, clock_suspect
from tradepartner.store import filing_index as stored_index
from tradepartner.store.db import StoreLockedError, _is_lock_error, configure_connection
from tradepartner.store.filing_index import FilingRow
from tradepartner.store.master import _is_plain_common
from tradepartner.timeutil import ensure_tz_aware_utc

#: The cache versions below each name a directory under `edgar.cache_dir`;
#: a bump never deletes the superseded tree (the runbook's "After an EDGAR
#: cache version bump" says how to remove it, #615).
#: Bumped when a parser change must re-stamp every cached accession.
PARSER_VERSION = 1
#: The per-CIK stamps file's record layout (T164c, #1358): 2 adds `items` as
#: a fifth element and the file's `items_refreshed` flag. Separate from
#: `PARSER_VERSION`, which also keys the facts and statement caches: a file in
#: the old layout is read as it is, never re-stamped (module docstring).
STAMPS_LAYOUT = 2
_OLD_STAMPS_LAYOUT = 1
#: Bumped when the layout of the per-CIK statement-facts cache (T77a, #660)
#: or `parse_statement_facts` changes and every CIK must be re-parsed.
STATEMENT_VERSION = 1
#: Bumped when a parser change must re-extract every cached FSN period.
#: Separate from `PARSER_VERSION`, which stays the per-CIK stamps' key: a
#: bump here re-downloads every period's zip (the PR states that cost).
#: 2: #609 (latest ddate per member, NULL shares, title whitespace);
#: 3: #1541 (exchange-axis listings, the release `cover-listings-1541`, T181);
#: 4: #1651/#1660 (`cover_split_contexts`, same release);
#: 5: #1675 (split contexts keep each class's symbol; quotes stripped; same release);
#: 6: `cover_split_contexts` backed out (owner, same release, pending #1682).
#: 7: `cover_split_contexts` back on, with `class_member_link` (release `rederive-1682`, T198).
FSN_VERSION = 7
#: Bumped when `parse_cover_page` changes and every per-document cover-page
#: parse (T11d) must be re-fetched and re-parsed. Deleting `edgar.cache_dir`
#: or bumping this switches a per-document accession back to its FSN row.
#: #615's nil-with-text refusal is no bump: a cached parse that skipped such
#: a fact keeps it until the next bump re-parses it.
#: 2: #609 (nil facts skipped, incomplete listings skipped and counted);
#: 3: #1541 (exchange-axis listings, the release `cover-listings-1541`, T181);
#: 4: #1651/#1660 (`cover_split_contexts`, same release);
#: 5: #1675 (split contexts keep each class's symbol; quotes stripped; same release);
#: 6: `cover_split_contexts` backed out (owner, same release, pending #1682).
#: 7: `cover_split_contexts` back on, with `class_member_link` (release `rederive-1682`, T198).
COVER_VERSION = 7
#: As `COVER_VERSION`, for per-document `parse_sgml_header` results (T11d).
HEADER_VERSION = 1
# Parsed 8-A exchange transfer pair, keyed by both accessions and Form 25 class.
TRANSFER_8A_VERSION = 1
#: As `COVER_VERSION`, for per-document `parse_delisting` results (T11f).
#: #3106 (linear script/style strip, size cap) shipped without a bump: its
#: output differs only for a document with an unclosed script or style tag or
#: over the cap, which EDGAR rejects or a one-page Form 25 never reaches, so
#: parses cached before it stand. A bump would re-download every Form 25.
DELISTING_VERSION = 1
#: The issuer HTML Form 25s `parse_delisting_html` read and found no class or
#: exchange in (`delisting_html_unread/v1/`, #3084): bump when that parser reads
#: more, so they are fetched again. A successful read goes to the
#: `DELISTING_VERSION` cache like an XML one, so only a `DELISTING_VERSION`
#: bump re-reads those (a parser change that alters successful readings needs it).
DELISTING_HTML_VERSION = 1
#: The per-document `parse_form25_evidence` cache (`delisting_evidence/v1/`, T327,
#: #2670): the provision only, beside (never inside) the `DELISTING_VERSION` cache.
FORM25_EVIDENCE_VERSION = 1
#: The filename-listing extract cache (`filename/v1/<cik>.json`, T184b, #1597):
#: names, prefix and 12(b) class/exchange pairs only, never a document.
FILENAME_VERSION = 1
#: Bumped when the layout of `check_failures`'s full-list file changes (#884).
FILING_FAILURES_LIST_VERSION = 1

#: Bumped to retry every accession in `failed_filings.json` (T11h): deleting
#: an entry by hand un-quarantines one accession; bumping this un-quarantines
#: every one and resets every count.
FAILURES_VERSION = 1

#: Registration forms (T11d): a ranged header is requested from
#: `edgar.header_start_year`, unlike periodic forms and 8-K, which only get
#: one inside the lag window.
_REGISTRATION_FORMS = frozenset({"S-1", "F-1", "10-12B"})

#: The four `dei` cover-page concepts FSN's `num.tsv`/`txt.tsv` are filtered
#: to while streaming each zip member (module docstring "Caches").
_FSN_SHARES_TAG = "EntityCommonStockSharesOutstanding"
_FSN_LISTING_TAGS = ("Security12bTitle", "TradingSymbol", "SecurityExchangeName")
_FSN_MEMBERS = ("sub.tsv", "num.tsv", "txt.tsv", "dim.tsv")
#: FSN's `num.tsv` `value` column is DECIMAL(28,4) (SEC's FSN data-set
#: readme): a share count FSN holds agrees with another source's value when
#: that value is within half a unit of the 4th decimal place (#610 X1). A
#: property of the data format, not a tunable threshold.
_FSN_DECIMALS = 4
_FSN_HALF_UNIT = Decimal(1).scaleb(-_FSN_DECIMALS) / 2

_EASTERN = ZoneInfo("America/New_York")
_DELISTING_FORMS = frozenset({"25", "25/A", "25-NSE", "25-NSE/A"})
#: Filed by the exchange, so the filer's own copy is not a delisting of the filer.
_EXCHANGE_FORMS = frozenset({"25-NSE", "25-NSE/A"})

Quarter = tuple[int, int]

_T = TypeVar("_T")


class FilenameFetchOutageError(RuntimeError):
    """Raised by `filename_listings` (#2934) once
    `edgar.filename_fetch_outage_ciks` CIKs in a row failed their
    filing-name fetch past the retries: an SEC outage, so the pass stops
    and the run fails closed rather than retrying every remaining CIK."""


class ItemOutageError(RuntimeError):
    """Raised by `_isolated` (#3822) once `edgar.filename_fetch_outage_ciks`
    items in a row failed their own fetch past the retries: an SEC outage, so
    the pass stops rather than fencing every remaining CIK one by one."""


def _item_failure(error: BaseException) -> str | None:
    """The cleaned message when `error` is ONE item's own failure (#3822): a
    parser's `ValueError`, a 404/410, a 5xx still failing after the retries,
    or a transport error (a timeout, a dropped connection); `None` for what
    must stop the run: a 403/429 block, any other HTTP status, a tripped
    path-safety guard (`InvalidFilingReferenceError`, a `ValueError` that is
    never an item's fault, #275) and a local `OSError` (a full disk). The
    caller re-raises on `None`."""
    if isinstance(error, edgar_raw.InvalidFilingReferenceError):
        return None
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status not in (404, 410) and not 500 <= status < 600:
            return None
    elif not isinstance(error, ValueError | httpx.TransportError):
        return None
    return f"{type(error).__name__}: {error}"


class FilingFailuresError(RuntimeError):
    """Raised by `check_failures()` (T11h) when the failure policy's
    thresholds are crossed; the chunk fails with no row written."""


@dataclass(frozen=True, slots=True)
class SubmissionRecord:
    """One filing reduced from a submissions payload. `accepted_at` is `None`
    only for an accession cached as unstampable."""

    accession: str
    form: str
    primary_document: str
    inline_xbrl: bool
    accepted_at: datetime | None
    #: The payload's 8-K `items` string verbatim (`""` when it lists none);
    #: `None` when unknown: a payload or page without the column, or a record
    #: from the old stamps layout not yet refreshed (T164c, #1358).
    items: str | None = None
    #: Present only on a freshly reduced submissions record; the stamps cache
    #: keeps its five-element layout and never persists this comparison input.
    filing_date: date | None = None


@dataclass
class _Submissions:
    """A CIK's submissions fetched so far in this instance (memoised for T11c)."""

    records: dict[str, SubmissionRecord]
    pages: list[str]
    fetched_at: datetime
    # #576: the API answered 200 `{}` for the payload or a page, so a missing
    # accession is not evidence the filing is unstampable.
    empty: bool = False


def _fallback_stamp(record: SubmissionRecord) -> SubmissionRecord:
    """#1686: `record` for the API fallback, its stamp never earlier than the
    true acceptance where that can be shown. SEC's API serves stamps late by
    New York's offset, or exact; a stamp that fits only a clock moved early (a
    session day before `EDGAR_FILING_DATE_CUTOFF` New York, the filing dated a
    later day) is moved late by the offset, which lands it on the true time.
    An early stamp that still fits its filing date cannot be told apart from a
    true one and is kept as served."""
    at, filed = record.accepted_at, record.filing_date
    if at is None or filed is None:
        return record
    local = at.astimezone(_EASTERN)
    if (
        is_session(local.date())
        and local.time() < EDGAR_FILING_DATE_CUTOFF
        and filed > local.date()
        and (offset := local.utcoffset()) is not None
    ):
        return replace(record, accepted_at=at - offset)
    return record


def _filing_date_or_none(value: Any) -> date | None:
    """A bad optional filing date disables only the clock comparison for its row."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def reduce_submissions(payload: Mapping[str, Any]) -> tuple[dict[str, SubmissionRecord], list[str]]:
    """Accession -> reduced record for a submissions payload or an older page,
    and the names of the older pages it lists. A malformed payload raises
    `ValueError`."""
    try:
        filings = payload.get("filings")
        columns = filings["recent"] if isinstance(filings, Mapping) else payload
        pages = [str(f["name"]) for f in filings.get("files", [])] if filings else []
        times = acceptance_times(payload)
        # T164c (#1358): `items` is optional; without the column it is
        # unknown (`None`), which is not the empty string.
        accessions = columns["accessionNumber"]
        items = columns.get("items")
        if items is None:
            items = [None] * len(accessions)
        raw_dates = columns.get("filingDate")
        filing_dates = [
            _filing_date_or_none(raw_dates[i])
            if isinstance(raw_dates, Sequence)
            and not isinstance(raw_dates, (str, bytes))
            and i < len(raw_dates)
            else None
            for i in range(len(accessions))
        ]
        records = {
            accession: SubmissionRecord(
                accession,
                form,
                str(doc),
                bool(ixbrl),
                times[accession],
                None if item is None else str(item),
                filed,
            )
            for accession, form, doc, ixbrl, item, filed in zip(
                accessions,
                columns["form"],
                columns["primaryDocument"],
                columns["isInlineXBRL"],
                items,
                filing_dates,
                strict=True,
            )
            # #1138: a blank `acceptanceDateTime` leaves its accession out of
            # `times` (#1055); skip it here too rather than aborting the
            # whole payload's reduce on `KeyError`. The caller treats a
            # missing accession as unstamped, same as one it never asked for.
            if accession in times
        }
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"submissions payload: malformed: {error!r}") from error
    return records, pages


def quarter_of(at: datetime) -> Quarter:
    """The calendar quarter of `at` in Eastern time (EDGAR's index quarters)."""
    eastern = at.astimezone(_EASTERN)
    return eastern.year, (eastern.month - 1) // 3 + 1


class EdgarFilingSource(FilingSource):
    """Filing records from SEC EDGAR. `client` and `clock` are injectable for
    tests; `.requests` counts the HTTP requests made through the client."""

    def __init__(
        self,
        settings: Settings,
        client: httpx.Client | None = None,
        clock: Callable[[], datetime] | None = None,
        *,
        reuse_cached: bool = False,
        event_forms: Sequence[str] = ("8-K", "8-K/A"),
        prefer_stored_index: bool = False,
        statement_backfill: bool = False,
    ) -> None:
        if not event_forms:
            raise ValueError("event_forms must name at least one form (spec: never empty)")
        if statement_backfill and not reuse_cached:
            raise ValueError("statement_backfill reads local caches only: it needs reuse_cached")
        self._settings = settings
        # #660 (`ingest --bulk-from-cache`): company facts always from the
        # cached `companyfacts.zip`, with no request for it.
        self._reuse_cached = reuse_cached
        # #2872/#2837 (T365's `--statement-backfill`): `statement_facts` reads
        # local caches only. FSN loads from the cached manifests (no listing,
        # `HEAD` or extraction, and no `filing_index()` first); a stored index
        # accession with no cached stamp is skipped and counted on
        # `.statement_stamps_missing`, never fetched; a CIK the cached zip
        # lacks whose statement cache holds an empty result under the same
        # latest accession is carried forward with no request, counted on
        # `.statement_absent_carried`. The per-CIK companyfacts API is still
        # asked otherwise (spec item 1 allows it).
        self._statement_backfill = statement_backfill
        self.statement_stamps_missing = 0
        self._stamps_missing: dict[str, int] = {}
        self.statement_absent_carried = 0
        self._absent_carried: set[str] = set()
        # #2932: the request hooks and the filename fetch counts also run on
        # `filename_listings`' pool threads, so their increments take this lock.
        self._count_lock = threading.Lock()
        self._client = client or httpx.Client(timeout=settings.edgar.request_timeout_seconds)
        hooks = self._client.event_hooks
        hooks["request"] = [*hooks.get("request", []), self._count]
        hooks["response"] = [*hooks.get("response", []), self._count_not_modified]
        self._client.event_hooks = hooks
        self._clock = clock or (lambda: datetime.now(UTC))
        self._started_at = ensure_tz_aware_utc(self._clock(), field_name="clock()")
        self._cache = Path(settings.edgar.cache_dir)
        # #578: the fetch pass's parse failures, for `ingest._prefetch`'s gate.
        self.validation_failures = ValidationFailures(self._cache / "validation", self._clock)
        self._submissions: dict[str, _Submissions] = {}
        # T164c (#1358): CIK -> its stamps file's `items_refreshed` flag, as
        # last read or written; the forms `filing_events` answers (T164e
        # passes `edgar.event_forms`); the counts, each CIK counted once.
        self._items_refreshed: dict[str, bool] = {}
        # #2632: the last parsed stamps file (CIK, records, items_refreshed),
        # dropped when that CIK's file is written.
        self._stamps_memo: tuple[str, dict[str, SubmissionRecord], bool, int, int] | None = None
        self._event_forms = frozenset(event_forms)
        self._events_counted: set[str] = set()
        self.filing_events_unstamped = 0
        self.filing_events_items_missing = 0
        self.filing_events_clock_suspect = 0
        self.filing_events_clock_suspect_accessions: list[str] = []
        self.sec_forms_counts: dict[str, int] = defaultdict(int)
        # Plan T348: the ingest driver's Form 4 XML keeper, called with each fetched
        # body before it is parsed; `None` (the archive off) fetches as before.
        self.form4_xml_keeper: Callable[[str, edgar_raw.FetchedXml], object] | None = None
        #: #4074: told `(done, total)` at each 13D accession, for the stage's heartbeat.
        self.sec_forms_tick: Callable[[int, int], object] | None = None
        # Plan T347: the driver's daily index keeper, called with each cached daily
        # file's body before it is parsed; `None` (the archive off) reads as before.
        self.daily_index_keeper: Callable[[DailyIndexFile, Path, bytes], object] | None = None
        self.sec_forms_requests: dict[str, int] = defaultdict(
            int,
            total=0,
            headers=0,
            submissions=0,
            submissions_pages=0,
            other=0,
            retries_backoffs=0,
        )
        self._sec_header_text: OrderedDict[tuple[str, str, int], str] = OrderedDict()
        # #3931: the stamp path's raw fetches started on worker threads
        # (`_prefetch_stamps`), keyed ("submissions", cik) and ("header", cik,
        # accession, size); taken out on the main thread by `_prefetched_or`.
        self._stamp_prefetch: dict[tuple[str, ...], Future[Any]] = {}
        # Started prefetches no longer in a slot but still running (a CIK done
        # before its worker): every wait for the pool waits for them too.
        self._stamp_orphans: list[Future[Any]] = []
        self._stamp_pool_open = False
        self.stamp_prefetch_unused = 0
        self._sec_forms_request_active = False
        self._sec_forms_chunk = False
        self._sec_forms_counted: set[tuple[str, str]] = set()
        self._clock_suspect_seen: set[tuple[str, str]] = set()
        self._open_quarters: dict[Quarter, str] = {}
        # #578: quarters whose form.idx did not parse, recorded once per instance.
        self._unparsed_quarters: set[Quarter] = set()
        self.requests = 0
        self.skipped_filers = 0
        self.unstamped_filings: list[UnstampedFiling] = []
        self._filing_index_entries: tuple[FilingIndexEntry, ...] | None = None
        # #2920: `_filing_index_entries` grouped by CIK, keyed to the tuple it
        # groups so a rebuilt index is never answered from an older one.
        self._entries_by_cik: (
            tuple[tuple[FilingIndexEntry, ...], dict[str, list[FilingIndexEntry]]] | None
        ) = None
        # #2920: the bound table's reads, made once per binding (`use_index`).
        self._stored: _StoredReads = _StoredReads()
        self._index_conn: duckdb.DuckDBPyConnection | None = None
        self._owned_index_conn: duckdb.DuckDBPyConnection | None = None
        self._index_checked = False
        self._index_released = False
        self._prefer_stored_index = prefer_stored_index
        self._index_new_rows: tuple[stored_index.FilingRow | stored_index.Listing, ...] = ()
        self._index_touched_ciks: frozenset[str] | None = None
        self._index_touched_only = False
        self._delisting_cursor: datetime | None = None
        self.fsn_duplicates = 0
        self.fsn_reissued = 0
        self.fsn_reissue_undetected = 0
        self.fsn_incomplete_listings = 0
        # #612: listings skipped (no title or exchange, #609) by this run's
        # per-document cover parses; as FSN's count, cache hits add nothing.
        self.cover_incomplete_listings = 0
        # #1541: exchange-axis listings whose member MIC names another venue
        # than their `SecurityExchangeName` (the value is kept), counted as
        # the incomplete listings are; 0 while `edgar.exchange_axis_listings`
        # is off.
        self.fsn_exchange_axis_mismatch = 0
        self.cover_exchange_axis_mismatch = 0
        self.fsn_missing = 0
        self._filing_index_ran = False
        self._fsn_ready = False
        self._fsn_failed_accessions: frozenset[str] = frozenset()
        # Every accession FSN extracted, under whichever CIK it keys the filing
        # to, and the in-range periods whose manifests load (the lag window).
        self._fsn_extracted_accessions: frozenset[str] = frozenset()
        self._fsn_loaded_periods: tuple[str, ...] = ()
        # #868: periods parsed cleanly after an earlier period failed whole,
        # so not written; they still set where the lag window starts.
        self._fsn_unwritten_periods: list[str] = []
        # T11f: Form 25/25-NSE primary documents skipped pre-fetch (not XML).
        self.pre_xml_delistings = 0
        self.pre_floor_delistings = 0
        self.unstamped_delistings = 0
        # #3084: issuer HTML Form 25s read (now or before) with no class or exchange.
        self.unread_html_delistings = 0
        # T11e: the `companyfacts.zip` path and member names once downloaded,
        # False once the per-CIK API was chosen, None until decided.
        self._facts_bulk: tuple[Path, frozenset[str]] | bool | None = None
        # #4027: the bulk zip's open handle (its central directory read once,
        # not per CIK), the file's (mtime_ns, size) when opened, and the lock
        # that serialises reads of the shared handle across threads.
        self._facts_zip: zipfile.ZipFile | None = None
        self._facts_zip_stamp: tuple[int, int] | None = None
        self._facts_zip_lock = threading.Lock()
        self._facts_memo: dict[tuple[str, str], _FactsCache] = {}
        # T77a (#660): plain counts set by the fetch pass (module docstring),
        # and the conflicts withheld, each listed once.
        self.statement_conflict_keys: list[StatementConflict] = []
        # #1566: what each CIK's reads currently list on `statement_conflict_keys`,
        # so a read restores its CIK's keys as it restores its counts (a conflict
        # a same-run refresh resolves leaves the list) instead of accumulating
        # the union of the run's reads.
        self._statement_conflict_keys: dict[str, tuple[StatementConflict, ...]] = {}
        self.statement_conflicts = 0
        self.statement_non_usd = 0
        self.statement_malformed = 0
        self.statement_unstampable = 0
        self.statement_none = 0
        self.statement_payload_trails = 0
        self.statement_no_parsed_rows = 0
        self._shares_seen: dict[str, set[str]] = {}
        self._statement_trailing: dict[str, set[str]] = {}
        self._statement_missing: dict[str, set[str]] = {}
        # CIK -> the key its statement cache was written or found under this
        # run (never the records), and the CIKs already counted.
        self._statement_filled: dict[str, str] = {}
        # The latest stamped accession asked for may be newer than the payload
        # reached. Keep it apart from the cache key so a trailing API answer is
        # reused within one run but a newly seen filing forces a refresh.
        self._statement_requested: dict[str, str] = {}
        self._statement_parse_counts: dict[str, tuple[int, int, int]] = {}
        self._statement_read_counts: dict[str, tuple[int, int, int]] = {}
        # T184b (#1597): the filename-listing fetch pass. `index`/`document`
        # fetches are the requests this instance issued; the rest count each
        # CIK's readings once per instance (`_filename_counted`).
        self.filename_index_fetches = 0
        self.filename_document_fetches = 0
        self.filename_10ks_read = 0
        self.filename_no_instance = 0
        self.filename_no_exchange = 0
        self.filename_form25_read = 0
        self.filename_form25_no_exhibit = 0
        self.filename_form25_uncached = 0
        # 10-Ks whose FSN entry predates #1624 (no `symbol_only` field): their
        # tag is unknown, not absent, so a prefix is never confirmed or
        # contradicted by it. Loud by design (release step 3 reads it).
        self.filename_fsn_no_symbol_only = 0
        # 10-Ks with no FSN entry at all (the tag cannot be known either).
        self.filename_fsn_missing = 0
        self._filename_counted: set[str] = set()
        # CIKs whose last `filename_listings` answer is known to be partial: a
        # reading failed, was quarantined, or a Form 25 was not in the
        # delisting cache. A caller must not derive a "no other reading" verdict
        # (`single_reading`) for such a CIK until a complete run.
        self.filename_incomplete_ciks: set[str] = set()
        # #2932: CIKs whose filename fetch failed past the retries (a 5xx, a
        # timeout, a connection error), each with its first error, in the
        # order asked; and every CIK that sent a filename fetch this run (a
        # fully cached CIK sends none), `check_failures`' denominator.
        self.filename_fetch_failed_ciks: dict[str, str] = {}
        self._filename_ciks_asked: set[str] = set()
        # #2934: CIKs in a row (of those that sent a fetch) whose filename
        # fetch failed past the retries; an answered fetch resets it.
        self._filename_failed_streak = 0
        # #3822: CIKs whose own item (a submissions page, a companyfacts
        # answer, an SGML header) failed past the retries, each with its first
        # error; fenced by `ingest._fence_set`. `_isolated_*` is the share
        # rule's count, `_isolated_streak` the outage rule's.
        self._item_failed: dict[str, str] = {}
        self._isolated_attempts = 0
        self._isolated_failures = 0
        self._isolated_streak = 0
        # T11h: the failure policy.
        self.failed_filings = 0
        self.quarantined = 0
        self.facts_missing = 0
        # #566: bulk zip members that are an empty object or carry no `cik`
        # (SEC ships `{}` members), treated as absent from the zip and asked
        # of the per-CIK API instead; counted for the run's summary.
        self.facts_bulk_empty = 0
        self.submissions_bulk_empty = 0
        # #2594: nightly bulk zips SEC answered `304 Not Modified`, so the
        # cached copy was kept; a count that never drops to 0 is a frozen zip.
        self.bulk_not_modified = 0
        # #576: per-CIK API answers of 200 `{}` (SEC's "nothing here").
        self.facts_api_empty = 0
        self.submissions_api_empty = 0
        # #1494: the SGML check of new per-CIK stamps (`_sgml_checked`): CIKs
        # whose payload disagreed with its anchor's header, CIKs written
        # unchecked (no anchor header read), stamps taken from their own
        # header, and stamps left out because their header did not read.
        self.stamp_check_mismatched_ciks = 0
        self.stamp_check_unread_ciks = 0
        self.stamps_from_sgml = 0
        # #3911: stamps copied from another CIK of the same batch, and
        # accessions left to their own fetch because those CIKs disagreed.
        self.stamps_reused = 0
        self.stamp_reuse_conflicts = 0
        self.stamps_sgml_unread = 0
        self.stamps_sgml_overlong = 0
        # #1686: after `edgar.stamp_sgml_fallback_runs` consecutive runs with no
        # readable anchor, a CIK's stamps are cached as the API served them.
        self.stamps_api_fallback = 0
        self.stamp_fallback_ciks = 0
        self._unread_counted: set[str] = set()
        # #599: a payload with `facts` but no `cik` (SEC ships this shape for
        # a few CIKs, identically from the zip and the API): identified by
        # the CIK it was requested under, not treated as absent.
        self.facts_bulk_keyless = 0
        self.facts_api_keyless = 0
        # #610 X2: (accession, fact name, capped date) keys where a company
        # value dated after acceptance was dropped because capping its date
        # made it collide with the value the filing reports for that date.
        self.facts_capped_dropped: set[tuple[str, str, date]] = set()
        # accession -> (error_class, base_form, message), skipped this run,
        # never yet written to failed_filings.json (that is `record_failures`'s
        # job, after an `ok` commit).
        self._pending_failures: dict[str, tuple[str, str, str]] = {}
        # Pending failures recorded from a fact collision (facts(): withholds
        # one key, not a fetch): counted toward `_check_cross_day_pairs` only,
        # never `_check_per_document_group`'s numerator.
        self._collision_failures: set[str] = set()
        # #3814: accessions whose failure is an SEC 5xx (transient), never quarantined.
        self._transient_failures: set[str] = set()
        # #3814: accessions `delistings()` skipped as before the document floor:
        # their stored failures are not judged and are retired on write.
        self._pre_floor_accessions: set[str] = set()
        # Accessions whose guarded fetch succeeded this run: their stale
        # failed_filings.json entries are pruned by `record_failures()`.
        self._succeeded_this_run: set[str] = set()
        # Per-document accessions this run fetched or read from their
        # per-document cache (#610 policy 1: cache hits count; quarantined
        # accessions do not): `check_failures`'s per-document denominator.
        self._per_document_attempted: set[str] = set()
        # Quarantined per-document accessions this run skipped: they stay in
        # the per-document share (numerator unless `accepted`, denominator
        # always), since a failed check can now quarantine (#610 policy 2)
        # and quarantine must never excuse a failure nobody accepted.
        self._quarantined_this_run: set[str] = set()
        self._failed_filings_cache: dict[str, dict[str, Any]] | None = None
        # FSN accessions newly recorded as failed by this run's own
        # `_extract_fsn_period` calls, folded into `.failed_filings`.
        self._fsn_extraction_failures_this_run = 0

    def _count(self, request: httpx.Request) -> None:
        with self._count_lock:
            self._count_locked(request)

    def _count_locked(self, request: httpx.Request) -> None:
        self.requests += 1
        if not self._sec_forms_request_active:
            return
        self.sec_forms_requests["total"] += 1
        path = request.url.path
        if path.endswith(".txt") and "/Archives/edgar/data/" in path:
            self.sec_forms_requests["headers"] += 1
        elif re.fullmatch(r"/submissions/CIK\d{10}\.json", path):
            self.sec_forms_requests["submissions"] += 1
        elif path.startswith("/submissions/"):
            self.sec_forms_requests["submissions_pages"] += 1
        else:
            self.sec_forms_requests["other"] += 1

    def _count_not_modified(self, response: httpx.Response) -> None:
        """Count a `304` to a conditional bulk-zip `GET` (#2594): the run kept
        its cached `submissions.zip` / `companyfacts.zip`."""
        if response.status_code == httpx.codes.NOT_MODIFIED and response.request.url.path.endswith(
            ".zip"
        ):
            with self._count_lock:
                self.bulk_not_modified += 1

    def _sec_header(self, cik: str, accession: str, size: int) -> str:
        key = (cik, accession, size)
        if key not in self._sec_header_text:
            fetch: Callable[[], str] = partial(
                edgar_raw.filing_sgml_header,
                cik,
                accession,
                header_bytes=size,
                settings=self._settings,
                client=self._client,
            )
            self._sec_header_text[key] = self._prefetched_header(cik, accession, size, fetch)()
            if len(self._sec_header_text) > 8:
                self._sec_header_text.popitem(last=False)
        else:
            self._sec_header_text.move_to_end(key)
        return self._sec_header_text[key]

    def _now(self) -> datetime:
        return ensure_tz_aware_utc(self._clock(), field_name="clock()")

    def _new_index_row_visible(self, row: stored_index.FilingRow | stored_index.Listing) -> bool:
        # A Listing is this run's uncommitted first row; a FilingRow can be a
        # revision whose publication (known_at) follows its acceptance.
        return row.accepted_at <= self._now() and (
            not isinstance(row, stored_index.FilingRow) or row.known_at <= self._now()
        )

    def _index_row_known_at(self, row: stored_index.FilingRow | stored_index.Listing) -> datetime:
        return row.known_at if isinstance(row, stored_index.FilingRow) else self._now()

    def use_index(
        self,
        conn: duckdb.DuckDBPyConnection,
        new_rows: Sequence[stored_index.FilingRow | stored_index.Listing] = (),
        *,
        touched_ciks: frozenset[str] | None = None,
        touched_only: bool = False,
    ) -> None:
        """Read stored filings plus this run's uncommitted listings for builds.

        The caller owns the connection and keeps it open through the build.
        Rows are read at this source's clock; a later revision cannot enter an
        earlier build. ``new_rows`` is independent of the incremental reader.

        ``touched_only`` (maintain's batch binding, #4085) says the caller keeps
        only the touched CIKs' rows of every cross-CIK read: `delistings` then
        stamps only the accessions a touched CIK lists, not every delisting CIK
        of the store. Every other binding (the nightly's) reads as before.
        """
        if touched_only and touched_ciks is None:
            raise ValueError("touched_only needs touched_ciks")
        if self._owned_index_conn is not None:
            self.close()
        self._index_checked = True
        self._index_released = False
        self._index_conn = conn
        self._index_new_rows = tuple(new_rows)
        self._index_touched_ciks = touched_ciks
        self._index_touched_only = touched_only
        self._filing_index_entries = None
        self._stored = _StoredReads()

    def index_from_store(self) -> None:
        """The bound stored index is this instance's filing index (#4079).

        For a per-CIK reader of the stored index (`maintain`): each CIK's history
        comes from `filing_index_for_cik`, so the full-history `filing_index()`
        (minutes and gigabytes on the production store) never runs, yet
        `_ensure_fsn` asks that the index be in place first. Raises unless a
        stored index is bound (`use_index`) and holds a committed quarter.
        """
        if self._index_conn is None:
            raise RuntimeError("index_from_store: use_index() must bind the stored index first")
        if stored_index.snapshot_id(self._index_conn) is None:
            raise RuntimeError("index_from_store: the stored index has no committed quarter")
        self._filing_index_ran = True

    def use_delisting_cursor(self, indexed_after: datetime | None) -> None:
        """Reuse stored episodes and read only newer Form 25 documents at night."""
        self._delisting_cursor = (
            ensure_tz_aware_utc(indexed_after, field_name="indexed_after")
            if indexed_after is not None
            else None
        )

    def _stored_delisting_filings(self) -> list[DelistingFiling]:
        """The already derived episodes needed by a fresh master build."""
        assert self._index_conn is not None
        where = "1 = 1"
        params: list[object] = [self._now(), self._now()]
        if self._index_touched_ciks is not None:
            where += " AND substr(d.security_id, 1, 10) IN (SELECT unnest(?::VARCHAR[]))"
            params.append(sorted(self._index_touched_ciks))
        rows = self._index_conn.execute(
            "WITH latest AS (SELECT * FROM delistings WHERE known_at <= ? "
            "QUALIFY row_number() OVER (PARTITION BY security_id, form, class_title, "
            "exchange, filed_at ORDER BY known_at DESC) = 1) "
            "SELECT substr(d.security_id, 1, 10), d.form, d.class_title, d.exchange, "
            "d.filed_at, d.effective_on, min(f.accession), count(DISTINCT f.accession) "
            "FROM latest d "
            "LEFT JOIN filing_index f ON f.cik = substr(d.security_id, 1, 10) "
            "AND f.form = d.form AND f.accepted_at = d.filed_at AND f.known_at <= ? "
            "WHERE " + where + " GROUP BY ALL ORDER BY d.filed_at, d.form, d.class_title",
            params,
        ).fetchall()
        return [
            DelistingFiling(
                cik,
                form,
                title,
                exchange,
                accession if count == 1 else f"stored:{cik}:{form}:{filed_at.isoformat()}",
                filed_at,
                effective_on,
            )
            for cik, form, title, exchange, filed_at, effective_on, accession, count in rows
        ]

    def _unresolved_delisting_accessions(self) -> set[str]:
        """Unresolved forms only for CIKs already in this nightly master batch."""
        if self._index_conn is None or not self._index_touched_ciks:
            return set()
        floor = self._settings.edgar.delisting_documents_since
        return {
            row[0]
            for row in self._index_conn.execute(
                "SELECT DISTINCT f.accession FROM filing_index f "
                "WHERE f.cik IN (SELECT unnest(?::VARCHAR[])) "
                "AND f.form IN ('25', '25/A', '25-NSE', '25-NSE/A') "
                "AND f.known_at <= ? AND f.accepted_at <= ? "
                "AND CAST(f.accepted_at AT TIME ZONE 'America/New_York' AS DATE) >= ? "
                "AND NOT EXISTS (SELECT 1 FROM delistings d "
                "WHERE substr(d.security_id, 1, 10) = f.cik "
                "AND d.form = f.form AND d.filed_at = f.accepted_at AND d.known_at <= ?)",
                [sorted(self._index_touched_ciks), self._now(), self._now(), floor, self._now()],
            ).fetchall()
        }

    def close(self) -> None:
        """Release a store connection opened for an explicit full repair, and
        the open `companyfacts.zip` handle (#4027; a later read reopens it)."""
        self._close_facts_zip()
        if self._owned_index_conn is not None:
            self._owned_index_conn.close()
            self._owned_index_conn = None
            self._index_conn = None

    def release_index(self) -> None:
        """End of the fetch pass: drop the repair's store handle (#2822).

        The handle is released so the dry run's read-only connection, the
        price read and other processes are not locked out between the fetch
        pass and the write. A later read on the raw source (the write step's
        `chain_candidates`, the SEC forms writer) reopens the same store in
        the writer's mode; a reopen that meets a read-only handle in this
        process fails closed with `StoreLockedError`, never walking the
        quarterly files instead.
        """
        self._close_facts_zip()
        if self._owned_index_conn is not None:
            self.close()
            self._index_released = True

    def _open_index(
        self, path: Path, *, read_only: bool = False, prefer_read_only: bool = False
    ) -> duckdb.DuckDBPyConnection:
        """A configured handle on the stored index (#3626).

        Read-only for the fetch pass (``prefer_read_only``), so other readers
        are not locked out while EDGAR is fetched; the writer's read-write
        mode on a reopen. ``prefer_read_only`` falls back to read-write only
        when this process already holds the store read-write (a first open
        inside a write chunk): the lock is already held, nothing new is
        taken. A lock or a same-process mode conflict is `StoreLockedError`
        with fixed text (no path, no PID).
        """
        try:
            try:
                conn = duckdb.connect(str(path), read_only=read_only or prefer_read_only)
            except duckdb.ConnectionException:
                if not prefer_read_only or read_only:
                    raise
                conn = duckdb.connect(str(path))
        except duckdb.IOException as exc:
            if _is_lock_error(exc):
                raise StoreLockedError("store busy: the filing index is locked") from None
            raise
        except duckdb.ConnectionException:
            raise StoreLockedError(
                "store busy: the filing index is open in this process in another mode"
            ) from None
        try:
            return configure_connection(conn, self._settings.store)
        except BaseException:
            conn.close()
            raise

    def _maybe_use_stored_index(self) -> None:
        """Full repair and rebuild commands use a completed index seed."""
        if self._index_released:
            # Reopen the index this run already checked and read; the seed
            # check is not repeated, so the run cannot switch readers midway.
            # The new handle reads committed rows only, never the writer's
            # open transaction; a repair run writes no filing_index row, so
            # it reads the rows the fetch pass read.
            conn = self._open_index(Path(self._settings.store.path))
            memo, reads = self._filing_index_entries, self._stored
            self.use_index(conn)
            self._filing_index_entries, self._stored = memo, reads  # same table, same clock
            reads.new_by_cik = None  # regrouped from this binding's (empty) new rows
            self._owned_index_conn = conn
            return
        if self._index_checked or not self._prefer_stored_index:
            return
        self._index_checked = True
        path = Path(self._settings.store.path)
        if not path.is_file():
            return
        # Read-only for the fetch pass (#3626): every use of this handle is
        # a read, and a read-write one would lock every other process out of
        # the store while EDGAR is fetched. Inside a write chunk of this
        # process it takes the writer's mode instead (DuckDB rejects mixed
        # modes in one process). The fetch pass releases it
        # (`release_index`); the reopen above is in the writer's mode.
        conn = self._open_index(path, prefer_read_only=True)
        try:
            # #2924: a statement backfill's `ok` row reads no index, so it
            # is not a seed and must not make a stale index look fresh.
            seed = conn.execute(
                "SELECT max(started_at) FROM ingestion_runs WHERE source = 'edgar_index' "
                "AND status = 'ok' AND mode <> 'statement_backfill'"
            ).fetchone()
            if seed is None or seed[0] is None:
                conn.close()
                return
            latest_edgar = conn.execute(
                "SELECT max(started_at) FROM ingestion_runs WHERE source = 'edgar' "
                "AND status = 'ok'"
            ).fetchone()
            if seed[0].astimezone(UTC).date() < self._now().date() or (
                latest_edgar is not None
                and latest_edgar[0] is not None
                and latest_edgar[0] > seed[0]
            ):
                raise RuntimeError("stored filing index is stale; rebuild the index before repair")
        except duckdb.CatalogException:
            conn.close()
            return  # a pre-T318 store has no cursor table
        except BaseException:
            conn.close()
            raise
        self.use_index(conn)
        self._owned_index_conn = conn

    def _index_for_cik(
        self, cik: str, *, first: bool = False
    ) -> list[stored_index.FilingRow | stored_index.Listing]:
        if self._index_conn is None:
            return []
        first_day = date(self._settings.edgar.index_first_year, 1, 1)
        if first:
            stored_rows = self._first_known_rows(cik)
        else:
            stored_rows = [
                row
                for row in stored_index.by_cik(self._index_conn, cik, self._now())
                if row.listed_on >= first_day
            ]
        by_key: dict[tuple[str, str], stored_index.FilingRow | stored_index.Listing] = {
            (row.cik, row.accession): row for row in stored_rows
        }
        for row in self._new_rows_of(cik):
            if self._new_index_row_visible(row) and row.listed_on >= first_day:
                key = (row.cik, row.accession)
                if first:
                    by_key.setdefault(key, row)
                elif key not in by_key or self._index_row_known_at(row) > self._index_row_known_at(
                    by_key[key]
                ):
                    by_key[key] = row
        return list(by_key.values())

    def _first_known_rows(self, cik: str) -> list[stored_index.FilingRow]:
        """One CIK's first-known table rows from `listed_on` >= the first year.

        #2920: callers ask once per issuer CIK (~58k), and each `cik=` read
        scans the whole table, so the first ask reads every issuer CIK (or,
        when the binding names its touched CIKs, every touched issuer) in one
        scan. A CIK outside that set is read alone, as before.
        """
        reads = self._stored
        if cik not in reads.loaded:
            touched = self._index_touched_ciks
            if touched is not None and cik not in touched:
                self._load_first_known({cik})
            else:
                issuers = self._stored_issuer_ciks()
                wanted = issuers & touched if touched is not None else issuers
                self._load_first_known((wanted | {cik}) - reads.loaded)
        return reads.first_rows.get(cik, [])

    def preload_first_known(self, ciks: Iterable[str]) -> None:
        """Read the first-known rows of every CIK in `ciks` in one scan.

        The fetch pass asks per CIK, and a CIK outside the stored issuer set
        would otherwise be read alone, one filtered scan of the whole table
        each. A CIK with no rows is recorded as loaded and empty. Same
        `known_at <= now` cut as the per-CIK read; a no-op without a bound
        index.
        """
        self._maybe_use_stored_index()
        if self._index_conn is None:
            return
        self._load_first_known(set(ciks) - self._stored.loaded)

    def _load_first_known(self, ciks: AbstractSet[str]) -> None:
        """Read `ciks`' first-known rows into this binding's reads, one scan."""
        assert self._index_conn is not None
        if not ciks:
            return
        if len(ciks) == 1:
            (only,) = ciks
            rows = stored_index.first_known(self._index_conn, self._now(), cik=only)
        else:
            rows = stored_index.first_known(self._index_conn, self._now(), ciks=ciks)
        first_day = date(self._settings.edgar.index_first_year, 1, 1)
        grouped = self._stored.first_rows
        for row in rows:
            if row.listed_on >= first_day:
                grouped.setdefault(row.cik, []).append(row)
        self._stored.loaded |= ciks

    def _new_rows_of(self, cik: str) -> list[stored_index.FilingRow | stored_index.Listing]:
        """This binding's uncommitted rows for `cik`, grouped once (#2920)."""
        reads = self._stored
        if reads.new_by_cik is None:
            reads.new_by_cik = {}
            for row in self._index_new_rows:
                reads.new_by_cik.setdefault(row.cik, []).append(row)
        return reads.new_by_cik.get(cik, [])

    def _read_stamps(self, cik: str) -> dict[str, SubmissionRecord]:
        """Use cache metadata but only the table's form and acceptance stamp."""
        self._maybe_use_stored_index()
        cached = self._load_stamps(cik)
        if self._index_conn is None:
            if self._statement_backfill:  # #2872: stamps come from `filing_index` alone
                raise RuntimeError("statement_backfill needs the stored filing index bound")
            return cached
        first_rows = self._index_for_cik(cik, first=True)
        missing = {row.accession for row in first_rows if row.accession not in cached}
        if self._statement_backfill:
            # #2872: skipped and counted (each CIK once per run), never fetched
            # and never given a run-time stamp.
            self.statement_stamps_missing += len(missing) - self._stamps_missing.get(cik, 0)
            self._stamps_missing[cik] = len(missing)
        elif missing:
            submissions = self._fetch_submissions(cik, missing)
            fetched = self._sgml_checked(
                cik,
                {a: submissions.records[a] for a in missing if a in submissions.records},
            )
            if fetched:
                cached.update(fetched)
                self._save_stamps(cik, cached)
        records: dict[str, SubmissionRecord] = {}
        for row in first_rows:
            prior = cached.get(row.accession)
            if prior is not None:
                records[row.accession] = replace(
                    prior, form=row.form, accepted_at=row.accepted_at, filing_date=row.filed_on
                )
        return records

    # --- the filing index --------------------------------------------------

    def filing_index(self, since: datetime | None = None) -> list[FilingIndexEntry]:
        """Rows of issuer CIKs (all their forms), stamped with acceptance
        times; unstamped rows go to `.unstamped_filings`, never the result."""
        if since is not None:
            since = ensure_tz_aware_utc(since, field_name="since")
        entries = self._all_filing_index_entries()
        if since is None:
            return list(entries)
        return [e for e in entries if e.accepted_at >= since]

    def _all_filing_index_entries(self) -> tuple[FilingIndexEntry, ...]:
        """The full issuer history, built once per index (#2920: read-only
        callers take this tuple, never a copy of millions of entries)."""
        self._maybe_use_stored_index()
        if self._filing_index_entries is not None:
            return self._filing_index_entries
        if self._index_conn is not None:
            return self._stored_filing_index()
        self.unstamped_filings, self._open_quarters = [], {}
        start = (self._settings.edgar.index_first_year, 1)
        last = quarter_of(self._now())
        quarters = [(y, q) for y in range(start[0], last[0] + 1) for q in range(1, 5)]
        quarters = [q for q in quarters if start <= q <= last]
        issuer_forms = set(self._settings.master.issuer_forms) - _DELISTING_FORMS
        filers: set[str] = set()
        issuers: set[str] = set()
        delisting_ciks: dict[str, set[str]] = {}
        for _, row in self._rows(quarters, last):
            filers.add(row.cik)
            if row.form in issuer_forms:
                issuers.add(row.cik)
            if row.form in _DELISTING_FORMS:
                delisting_ciks.setdefault(row.accession, set()).add(row.cik)
                if not _filed_by(row):
                    issuers.add(row.cik)  # the subject of a delisting
        self.skipped_filers = len(filers - issuers)

        # #2616: the full history is millions of rows, so each kept row shares
        # one string per CIK, company name and form (and one date per day)
        # instead of carrying the parser's own copies; each CIK's rows are
        # dropped as its entries are made, and `_stamp_each` holds one CIK's
        # stamps at a time, so the rows, the stamps and the entries are never
        # all held at once.
        strings: dict[str, str] = {}
        days: dict[date, date] = {}
        kept: dict[str, dict[str, tuple[UnstampedFiling, Quarter]]] = {}
        for quarter, row in self._rows(quarters, last):
            if row.cik not in issuers:
                continue
            if (
                row.form in _EXCHANGE_FORMS
                and _filed_by(row)
                and len(delisting_ciks[row.accession]) > 1
            ):
                continue  # the exchange's copy of a 25-NSE; the subject company keeps it
            rows = kept.get(row.cik)
            if rows is None:
                rows = kept[strings.setdefault(row.cik, row.cik)] = {}
            if row.accession not in rows:
                shared = UnstampedFiling(
                    strings.setdefault(row.cik, row.cik),
                    strings.setdefault(row.company_name, row.company_name),
                    strings.setdefault(row.form, row.form),
                    row.accession,
                    days.setdefault(row.filed_on, row.filed_on),
                )
                rows[row.accession] = (shared, quarter)
        del strings, days

        entries: list[FilingIndexEntry] = []
        unstamped: list[UnstampedFiling] = []
        for cik, stamps in self._stamp_each(kept):
            for accession, (row, _) in kept.pop(cik).items():
                record = stamps.get(accession)
                if record is None or record.accepted_at is None:
                    unstamped.append(row)
                else:
                    at = record.accepted_at
                    entries.append(
                        FilingIndexEntry(row.cik, row.company_name, row.form, accession, at)
                    )
        entries.sort(key=lambda e: (e.accepted_at, e.accession, e.cik))
        self.unstamped_filings = sorted(unstamped, key=lambda r: (r.filed_on, r.accession, r.cik))
        self._filing_index_ran = True
        self._filing_index_entries = tuple(entries)
        del entries
        return self._filing_index_entries

    def _stored_filing_index(self) -> tuple[FilingIndexEntry, ...]:
        """Full issuer history from the table under the quarterly walk's rules."""
        assert self._index_conn is not None
        issuers = self._stored_issuer_ciks()
        self._load_first_known(issuers - self._stored.loaded)  # #2920: one scan
        entries = [entry for cik in sorted(issuers) for entry in self._issuer_entries(cik)]
        entries.sort(key=lambda entry: (entry.accepted_at, entry.accession, entry.cik))
        self.unstamped_filings = [
            row
            for row in self._pending_rows()
            if row.cik in issuers and not self._pending_exchange_copy(row)
        ]
        self._filing_index_entries = tuple(entries)
        self._filing_index_ran = True
        return self._filing_index_entries

    def _stored_issuer_ciks(self) -> frozenset[str]:
        """Apply the quarterly walk's issuer and delisting-subject rule, once
        per binding (#2920)."""
        assert self._index_conn is not None
        if self._stored.issuers is None:
            self._stored.issuers = frozenset(self._read_stored_issuer_ciks())
        return self._stored.issuers

    def _read_stored_issuer_ciks(self) -> set[str]:
        assert self._index_conn is not None
        issuer_forms = set(self._settings.master.issuer_forms) - _DELISTING_FORMS
        first_day = date(self._settings.edgar.index_first_year, 1, 1)
        placeholders = ", ".join("?" for _ in issuer_forms)
        issuers = {
            row[0]
            for row in self._index_conn.execute(
                f"SELECT DISTINCT cik FROM filing_index WHERE form IN ({placeholders}) "
                "AND known_at <= ? AND listed_on >= ?",
                [*sorted(issuer_forms), self._now(), first_day],
            ).fetchall()
        }
        for form in _DELISTING_FORMS:
            for first_row in stored_index.first_known(self._index_conn, self._now(), form=form):
                if first_row.listed_on >= first_day and not _filed_by(first_row):
                    issuers.add(first_row.cik)
        for fresh_row in self._index_new_rows:
            if (
                self._new_index_row_visible(fresh_row)
                and fresh_row.listed_on >= first_day
                and (
                    fresh_row.form in issuer_forms
                    or (fresh_row.form in _DELISTING_FORMS and not _filed_by(fresh_row))
                )
            ):
                issuers.add(fresh_row.cik)
        for pending in self._pending_rows():
            if pending.form in issuer_forms or (
                pending.form in _DELISTING_FORMS and not _filed_by(pending)
            ):
                issuers.add(pending.cik)
        return issuers

    def _pending_rows(
        self, forms: Collection[str] | None = None, *, cik: str | None = None
    ) -> list[UnstampedFiling]:
        """Visible pending rows, read once per binding (#2920) and filtered here."""
        assert self._index_conn is not None
        if self._stored.pending is None:
            rows = self._index_conn.execute(
                "SELECT cik, company_name, form, accession, filed_on FROM filing_index_pending "
                "WHERE listed_on <= ? AND listed_on >= ? "
                "ORDER BY listed_on, list_position NULLS LAST, cik",
                [
                    self._now().astimezone(_EASTERN).date(),
                    date(self._settings.edgar.index_first_year, 1, 1),
                ],
            ).fetchall()
            self._stored.pending = tuple(
                UnstampedFiling(row_cik, name, form, accession, filed_on)
                for row_cik, name, form, accession, filed_on in rows
            )
        return [
            row
            for row in self._stored.pending
            if (forms is None or row.form in forms) and (cik is None or row.cik == cik)
        ]

    def _table_ciks_of(self, accession: str) -> frozenset[str]:
        """The CIKs `accession_listing_order` lists for an exchange-form or
        pending accession, every such accession read in one scan (#2920)."""
        assert self._index_conn is not None
        reads = self._stored
        if reads.accession_ciks is None:
            reads.accession_ciks = dict(
                stored_index.ciks_by_accession(
                    self._index_conn,
                    self._now(),
                    forms=_EXCHANGE_FORMS,
                    accessions={row.accession for row in self._pending_rows(_EXCHANGE_FORMS)},
                )
            )
        found = reads.accession_ciks.get(accession)
        if found is None:  # e.g. only this run's uncommitted listing: read alone, once
            found = frozenset(
                row.cik
                for row in stored_index.accession_listing_order(
                    self._index_conn, accession, self._now()
                )
            )
            reads.accession_ciks[accession] = found
        return found

    def _pending_exchange_copy(self, row: UnstampedFiling) -> bool:
        if row.form not in _EXCHANGE_FORMS or not _filed_by(row):
            return False
        assert self._index_conn is not None
        pending = self._pending_rows(_EXCHANGE_FORMS)
        ciks = set(self._table_ciks_of(row.accession))
        ciks.update(r.cik for r in pending if r.accession == row.accession)
        return len(ciks) > 1

    def _exchange_copy(self, row: stored_index.FilingRow | stored_index.Listing) -> bool:
        if row.form not in _EXCHANGE_FORMS or not _filed_by(row):
            return False
        assert self._index_conn is not None
        ciks = set(self._table_ciks_of(row.accession))
        ciks.update(
            listed.cik
            for listed in self._index_new_rows
            if listed.accession == row.accession and self._new_index_row_visible(listed)
        )
        return len(ciks) > 1

    def _is_issuer_cik(self, cik: str) -> bool:
        # #2920: the per-binding issuer set holds every CIK this rule can
        # accept (it reads any revision, this the first-known one), so a CIK
        # outside it is answered without reading its rows.
        if cik not in self._stored_issuer_ciks():
            return False
        issuer_forms = set(self._settings.master.issuer_forms) - _DELISTING_FORMS
        return any(
            row.form in issuer_forms or (row.form in _DELISTING_FORMS and not _filed_by(row))
            for row in (*self._index_for_cik(cik, first=True), *self._pending_rows(cik=cik))
        )

    def _issuer_entries(self, cik: str) -> list[FilingIndexEntry]:
        return [
            FilingIndexEntry(row.cik, row.company_name, row.form, row.accession, row.accepted_at)
            for row in self._index_for_cik(cik, first=True)
            if row.form not in _EXCHANGE_FORMS or not self._exchange_copy(row)  # #4009: per row
        ]

    def _stored_form_rows(
        self,
        forms: Collection[str],
        *,
        first: bool,
        accepted_after: datetime | None = None,
        indexed_after: datetime | None = None,
        accessions: Collection[str] | None = None,
    ) -> list[stored_index.FilingRow | stored_index.Listing]:
        """Visible table rows of selected forms, with uncommitted rows added."""
        assert self._index_conn is not None
        rows: list[stored_index.FilingRow | stored_index.Listing] = []
        for form in forms:
            if first:
                rows.extend(
                    stored_index.first_known(
                        self._index_conn,
                        self._now(),
                        form=form,
                        accepted_after=accepted_after,
                        indexed_after=indexed_after,
                        accessions=accessions,
                    )
                )
            else:
                rows.extend(stored_index.by_form(self._index_conn, form, self._now()))
        first_day = date(self._settings.edgar.index_first_year, 1, 1)
        rows = [row for row in rows if row.listed_on >= first_day]
        by_key: dict[tuple[str, str], stored_index.FilingRow | stored_index.Listing] = {
            (row.cik, row.accession): row for row in rows
        }
        for row in self._index_new_rows:
            if (
                row.form in forms
                and self._new_index_row_visible(row)
                and row.listed_on >= first_day
                and (accepted_after is None or row.accepted_at > accepted_after)
                and (accessions is None or row.accession in accessions)
            ):
                key = (row.cik, row.accession)
                if first:
                    by_key.setdefault(key, row)
                elif key not in by_key or self._index_row_known_at(row) > self._index_row_known_at(
                    by_key[key]
                ):
                    by_key[key] = row
        # The stored API supplies first-listing metadata for shared accessions.
        # Physical insertion order changes during rebuilds and restamps.
        counts: dict[str, int] = {}
        for row in by_key.values():
            counts[row.accession] = counts.get(row.accession, 0) + 1
        # #2921: every shared accession's listing order in one scan.
        shared = [accession for accession, count in counts.items() if count > 1]
        order_rows = {
            (row.cik, row.accession): row
            for listed in stored_index.accession_listing_orders(
                self._index_conn, shared, self._now()
            ).values()
            for row in listed
        }

        def listing_key(
            row: stored_index.FilingRow | stored_index.Listing,
        ) -> tuple[date, bool, int, str]:
            listed = order_rows.get((row.cik, row.accession), row)
            return (
                listed.listed_on,
                listed.list_position is None,
                listed.list_position if listed.list_position is not None else 0,
                listed.cik,
            )

        return sorted(
            by_key.values(),
            key=lambda row: (
                row.accepted_at,
                row.accession,
                listing_key(row),
            ),
        )

    def filing_index_for_cik(self, cik: str) -> list[FilingIndexEntry]:
        """Read one CIK's complete visible history from the table when bound."""
        self._maybe_use_stored_index()
        if self._index_conn is None:
            # #2920: grouped once per walked index, not a scan of it per CIK.
            entries = self._all_filing_index_entries()
            grouped = self._entries_by_cik
            if grouped is None or grouped[0] is not entries:
                by_cik: dict[str, list[FilingIndexEntry]] = {}
                for entry in entries:
                    by_cik.setdefault(entry.cik, []).append(entry)
                grouped = self._entries_by_cik = (entries, by_cik)
            return list(grouped[1].get(cik, ()))
        return self._issuer_entries(cik) if self._is_issuer_cik(cik) else []

    def filing_index_for_forms(self, forms: Collection[str]) -> list[FilingIndexEntry]:
        """Read selected forms across CIKs, including filer-only CIKs."""
        self._maybe_use_stored_index()
        if self._index_conn is None:
            return [entry for entry in self._all_filing_index_entries() if entry.form in forms]
        issuers = self._stored_issuer_ciks()
        return [
            FilingIndexEntry(row.cik, row.company_name, row.form, row.accession, row.accepted_at)
            for row in self._stored_form_rows(forms, first=True)
            if row.cik in issuers and not self._exchange_copy(row)
        ]

    def _stored_13d_rows(self, forms: Collection[str]) -> list[UnstampedFiling]:
        assert self._index_conn is not None
        cutoff = self._settings.events.sec_forms_backfill_start
        first_rows = self._stored_form_rows(forms, first=True)
        latest = {
            (row.cik, row.accession): row for row in self._stored_form_rows(forms, first=False)
        }
        for row in first_rows:
            revision = latest[(row.cik, row.accession)]
            if (row.filed_on >= cutoff) != (revision.filed_on >= cutoff):
                self._sec_count("sec_forms_cutoff_corrected", row.accession)
        selected = [
            UnstampedFiling(row.cik, row.company_name, row.form, row.accession, row.filed_on)
            for row in first_rows
            if row.filed_on >= cutoff
        ]
        selected.extend(row for row in self._pending_rows(forms) if row.filed_on >= cutoff)
        return list(first_per_accession(selected).values())

    def _incremental_daily_rows(self, file: DailyIndexFile) -> tuple[UnstampedFiling, ...]:
        """Parse one listed daily file, translating its YYYYMMDD dates for form.idx."""
        parts = file.name.split(".")
        day = date.fromisoformat(parts[1])
        quarter = (day.month - 1) // 3 + 1
        path = edgar_raw.daily_index_file(
            day.year, quarter, file, settings=self._settings, client=self._client
        )
        body = path.read_bytes()
        if self.daily_index_keeper is not None:
            self.daily_index_keeper(file, path, body)  # kept before it is parsed
        return parse_daily_body(body)  # shared with the raw re-derive (T352)

    def _incremental_stamps(
        self, rows: Mapping[str, Mapping[str, tuple[UnstampedFiling, tuple[int, int]]]]
    ) -> dict[tuple[str, str], datetime | None]:
        """Use the existing cache and SGML-checked stamping path for candidates."""
        return {
            (cik, accession): record.accepted_at
            for cik, records in self._stamp(rows).items()
            for accession, record in records.items()
        }

    def _incremental_walk(
        self,
        state: IncrementalIndexState,
        new_issuers: set[str],
        filers: Mapping[str, tuple[tuple[int, int], tuple[int, int]]],
        now: datetime,
        read_daily: Callable[[DailyIndexFile], tuple[UnstampedFiling, ...]],
    ) -> Iterator[tuple[UnstampedFiling, date, bool, tuple[int, int]]]:
        """Walk each quarter once for all newly identified issuer CIKs."""
        first_quarter = min(filers[cik][0] for cik in new_issuers)
        last = max(filers[cik][1] for cik in new_issuers)
        quarter = first_quarter
        while quarter <= last:
            year, number = quarter
            # A quarter the index walk did not date (it settled only by this
            # run's `now`; a rebuild's later chunk clock, #3908) takes the open
            # branch below, which reads or lists its daily files; if the index
            # walk did not list any for a settled quarter it fails closed there.
            if self._settled(quarter, now) and quarter in state.settled_listed_on:
                path = self._cache / "index" / f"{year}-QTR{number}.idx.gz"
                text = gzip.decompress(path.read_bytes()).decode("utf-8")
                listed_on = state.settled_listed_on[quarter]
                yield from (
                    (r, listed_on, False, quarter)
                    for r in parse_filing_index(text, {}).unstamped
                    if r.cik in new_issuers
                )
            else:
                files = [
                    f
                    for f in state.daily_files
                    if (
                        date.fromisoformat(f.name.split(".")[1]).year,
                        (date.fromisoformat(f.name.split(".")[1]).month - 1) // 3 + 1,
                    )
                    == quarter
                ]
                if not files:
                    raise ValueError(f"unsettled quarter {quarter} has no daily listing")
                for file in files:
                    day = date.fromisoformat(file.name.split(".")[1])
                    yield from (
                        (r, day, True, quarter) for r in read_daily(file) if r.cik in new_issuers
                    )
            quarter = (year + 1, 1) if number == 4 else (year, number + 1)

    def incremental_index(self, state: IncrementalIndexState) -> IncrementalIndexResult:
        """Propose daily, pending and reconcile rows without writing the store."""
        now = ensure_tz_aware_utc(state.now, field_name="state.now")
        stored: dict[tuple[str, str], FilingRow] = {}
        for r in state.stored:
            key = (r.cik, r.accession)
            if key not in stored or r.known_at > stored[key].known_at:
                stored[key] = r
        filers = dict(state.filers)
        known_issuers = set(state.issuer_ciks)
        issuer_forms = set(self._settings.master.issuer_forms) - _DELISTING_FORMS
        kept_forms = _DELISTING_FORMS | set(self._settings.events.sec_forms)
        selected = tuple(
            sorted(daily_files_to_read(state.daily_files, state.file_cursors), key=lambda f: f.name)
        )
        parsed_daily: dict[str, tuple[UnstampedFiling, ...]] = {}

        def read_daily(file: DailyIndexFile) -> tuple[UnstampedFiling, ...]:
            if file.path not in parsed_daily:
                parsed_daily[file.path] = self._incremental_daily_rows(file)
            return parsed_daily[file.path]

        daily: list[tuple[UnstampedFiling, date, bool, tuple[int, int]]] = []
        new_issuers: set[str] = set()
        for file in selected:
            day = date.fromisoformat(file.name.split(".")[1])
            quarter = (day.year, (day.month - 1) // 3 + 1)
            seen: set[tuple[str, str]] = set()
            for row in read_daily(file):
                key = (row.cik, row.accession)
                if key in seen:
                    continue
                seen.add(key)
                start, end = filers.get(row.cik, (quarter, quarter))
                filers[row.cik] = min(start, quarter), max(end, quarter)
                if row.form in issuer_forms and row.cik not in known_issuers:
                    new_issuers.add(row.cik)
                if (
                    row.form in _DELISTING_FORMS
                    and not _filed_by(row)
                    and row.cik not in known_issuers
                ):
                    new_issuers.add(row.cik)
                daily.append((row, day, True, quarter))
        counts: dict[str, int] = defaultdict(int)
        quarterly_rows: list[tuple[UnstampedFiling, date, bool, tuple[int, int]]] = []
        latest_for_reconcile = {
            key: StoredRow(r.cik, r.accession, r.form, r.company_name, r.filed_on, r.listed_on)
            for key, r in stored.items()
        }
        for row, day, _, _ in daily:
            key = (row.cik, row.accession)
            have = latest_for_reconcile.get(key)
            if (
                have is not None
                and day >= have.listed_on
                and (row.form, row.company_name) == (have.form, have.company_name)
            ):
                latest_for_reconcile[key] = StoredRow(
                    row.cik, row.accession, row.form, row.company_name, row.filed_on, day
                )
        for quarter, (text, listed_on) in sorted(state.quarterly.items()):
            if not self._settled(quarter, now):
                continue
            parsed = parse_filing_index(text, {}).unstamped
            for row in parsed:
                start, end = filers.get(row.cik, (quarter, quarter))
                filers[row.cik] = min(start, quarter), max(end, quarter)
            file_rows = [
                FileRow(r.cik, r.accession, r.form, r.company_name, r.filed_on) for r in parsed
            ]
            outcome = reconcile_quarter(
                file_rows,
                quarter=IndexQuarter(*quarter),
                listed_on=listed_on,
                stored=latest_for_reconcile.values(),
                issuer_ciks=known_issuers | new_issuers,
                issuer_forms=issuer_forms,
                kept_forms=kept_forms,
            )
            new_issuers.update(outcome.new_issuer_ciks)
            new_issuers.update(
                r.cik
                for r in parsed
                if r.form in _DELISTING_FORMS and not _filed_by(r) and r.cik not in known_issuers
            )
            counts["index_reconcile_added"] += len(outcome.to_add)
            counts["index_reconcile_absent"] += outcome.absent
            counts["index_refused"] += outcome.refused_count
            counts["index_stale_listing"] += outcome.stale
            wanted = {(r.cik, r.accession) for r in outcome.to_add + outcome.revisions}
            quarterly_rows.extend(
                (r, listed_on, False, quarter) for r in parsed if (r.cik, r.accession) in wanted
            )
        # A newly identified issuer contributes its complete earlier history. Read
        # one quarter at a time for all such CIKs; settled files must be cached.
        walk = (
            list(self._incremental_walk(state, new_issuers, filers, now, read_daily))
            if new_issuers
            else []
        )
        candidates = list(dict.fromkeys(daily + walk + quarterly_rows))
        pending = {(r.cik, r.accession): r for r in state.pending}
        grouped: dict[
            tuple[str, str], list[tuple[UnstampedFiling, date, bool, tuple[int, int]]]
        ] = {}
        pair_ciks: dict[str, set[str]] = defaultdict(set)
        for row, _, _, _ in candidates:
            pair_ciks[row.accession].add(row.cik)
        for stored_row in state.stored:
            pair_ciks[stored_row.accession].add(stored_row.cik)
        paired_accessions = {
            r.accession
            for r, _, _, _ in candidates
            if r.form in _EXCHANGE_FORMS and not _filed_by(r)
        }
        paired_accessions.update(
            r.accession
            for r in state.stored
            if r.form in _EXCHANGE_FORMS and int(r.accession[:10]) != int(r.cik)
        )
        allowed_ciks = known_issuers | new_issuers
        for row, listed_on, is_daily, quarter in candidates:
            if (
                row.form in _EXCHANGE_FORMS
                and _filed_by(row)
                and row.accession in paired_accessions
                and len(pair_ciks[row.accession]) > 1
            ):
                continue
            if row.cik not in allowed_ciks and row.form not in kept_forms:
                continue
            grouped.setdefault((row.cik, row.accession), []).append(
                (row, listed_on, is_daily, quarter)
            )
        for key, pending_row in pending.items():
            grouped.setdefault(key, []).insert(
                0,
                (
                    UnstampedFiling(
                        pending_row.cik,
                        pending_row.company_name,
                        pending_row.form,
                        pending_row.accession,
                        pending_row.filed_on,
                        pending_row.list_position,
                    ),
                    pending_row.listed_on,
                    True,
                    (pending_row.filed_on.year, (pending_row.filed_on.month - 1) // 3 + 1),
                ),
            )
        stamp_input: dict[str, dict[str, tuple[UnstampedFiling, tuple[int, int]]]] = {}
        for key, listings in grouped.items():
            first_pending = listings.pop(0) if key in pending else None
            listings.sort(key=lambda item: (item[1], not item[2]))
            if first_pending is not None:
                listings.insert(0, first_pending)
            row = listings[0][0]
            # #3041: the unstampable decision settles by the first listing's
            # filed_on quarter (T323a, as `sec_form_stamp` and the delisting
            # path do), fresh or pending. Not the pending row's listed_on, which
            # a settled form.idx's Last-Modified puts a quarter late, nor the
            # source file's quarter, which T318's pending table does not keep:
            # either would let a rebuild and an incremental store decide apart.
            stamp_input.setdefault(key[0], {})[key[1]] = (
                row,
                (row.filed_on.year, (row.filed_on.month - 1) // 3 + 1),
            )
        stamps = self._incremental_stamps(stamp_input)
        # #2858: a pending row holds only its first listing, so a later listing of
        # the accession (a filed_on correction) sits in a daily file the cursor has
        # passed. When the stamp arrives, read the cached daily files after the
        # first listing again, as a rebuild of the quarter would.
        stamped_now = {
            key: pending[key].listed_on
            for key in pending
            if stamps.get(key) is not None and key not in stored
        }
        if stamped_now:
            earliest = min(stamped_now.values())
            for file in sorted(state.daily_files, key=lambda f: f.name):
                day = date.fromisoformat(file.name.split(".")[1])
                if day < earliest or file in selected:
                    continue
                quarter = (day.year, (day.month - 1) // 3 + 1)
                seen_late: set[tuple[str, str]] = set()
                for row in read_daily(file):
                    key = (row.cik, row.accession)
                    if (
                        key in seen_late
                        or key not in stamped_now
                        or day <= stamped_now[key]
                        or (row.cik not in allowed_ciks and row.form not in kept_forms)
                    ):
                        continue
                    seen_late.add(key)
                    grouped[key].append((row, day, True, quarter))
        rows_out: list[FilingRow] = []
        source_daily: list[bool] = []
        changed_ciks: set[str] = set()
        for key, listings in grouped.items():
            first, first_day, first_daily, _ = listings[0]
            old = stored.get(key)
            stamp = stamps.get(key)
            if old is not None and stamp is not None and stamp != old.accepted_at:
                changed_ciks.add(key[0])
                counts["index_stamp_changed"] += 1
                continue
            if old is None:
                if stamp is None:
                    pending.setdefault(
                        key,
                        PendingIndexRow(
                            first.cik,
                            first.accession,
                            first.form,
                            first.company_name,
                            first.filed_on,
                            first_day,
                            first.list_position,
                        ),
                    )
                    if any(r.filed_on != first.filed_on for r, _, _, _ in listings[1:]):
                        counts["index_pending_filed_on_changed"] += 1
                    continue
                if stamp > now:
                    raise ValueError("acceptance after run clock")
                pending.pop(key, None)
                old = FilingRow(
                    first.cik,
                    first.accession,
                    first.form,
                    first.company_name,
                    first.filed_on,
                    stamp,
                    first_day,
                    stamp,
                    now,
                    first.list_position,
                )
                rows_out.append(old)
                source_daily.append(first_daily)
                counts["index_added"] += 1
                listings = listings[1:]
            if not listings:
                continue
            eligible = [
                (r, day, daily_file)
                for r, day, daily_file, _ in listings
                if day > old.listed_on or (day == old.listed_on and daily_file)
            ]
            counts["index_stale_listing"] += sum(
                1 for _, day, _, _ in listings if day < old.listed_on
            )
            valid = [
                (r, day, daily_file)
                for r, day, daily_file in eligible
                if (r.form, r.company_name) == (old.form, old.company_name)
            ]
            counts["index_refused"] += len(eligible) - len(valid)
            if valid:
                row, day, is_daily = max(
                    enumerate(valid), key=lambda item: (item[1][1], item[1][2], item[0])
                )[1]
                if row.filed_on != old.filed_on:
                    rows_out.append(
                        FilingRow(
                            old.cik,
                            old.accession,
                            old.form,
                            old.company_name,
                            row.filed_on,
                            old.accepted_at,
                            day,
                            now,
                            now,
                            old.list_position,
                        )
                    )
                    source_daily.append(is_daily)
                    counts["index_revised"] += 1
        return IncrementalIndexResult(
            tuple(rows_out),
            tuple(pending.values()),
            filers,
            selected,
            counts,
            frozenset(changed_ciks),
            tuple(source_daily),
        )

    def _rows(
        self, quarters: Sequence[Quarter], open_quarter: Quarter
    ) -> Iterator[tuple[Quarter, UnstampedFiling]]:
        """Every row of every quarter's index, undated (the parser is given no
        acceptance times, so it returns each row with its filing date only).

        A quarter whose `form.idx` does not parse is recorded on
        `.validation_failures` (#578) and skipped whole, as if absent, by
        this walk and every later one on this instance (`filing_index` walks
        twice, `delistings` twice more), so it is recorded once. The cached
        file is kept as it is."""
        for quarter in quarters:
            if quarter in self._unparsed_quarters:
                continue
            text = self._index_text(quarter, open_quarter)
            parsed = self.validation_failures.collect(
                "form.idx", f"{quarter[0]}-QTR{quarter[1]}", partial(parse_filing_index, text, {})
            )
            if parsed is None:
                self._unparsed_quarters.add(quarter)
                continue
            for row in parsed.unstamped:
                yield quarter, row

    def _index_text(self, quarter: Quarter, open_quarter: Quarter) -> str:
        if quarter in self._open_quarters:
            return self._open_quarters[quarter]
        path = self._cache / "index" / f"{quarter[0]}-QTR{quarter[1]}.idx.gz"
        try:
            return gzip.decompress(path.read_bytes()).decode("utf-8")
        except (OSError, EOFError, UnicodeDecodeError, zlib.error):
            pass  # absent, truncated or corrupt: fetch it again
        try:
            text = edgar_raw.filing_index_quarter(
                *quarter, settings=self._settings, client=self._client
            )
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 404 or quarter != open_quarter:
                raise
            text = ""  # the open quarter's index may not exist yet
        if self._settled(quarter, self._now()):
            edgar_raw.write_atomic(path, gzip.compress(text.encode("utf-8"), mtime=0))
        else:
            self._open_quarters[quarter] = text
        return text

    def _settled(self, quarter: Quarter, at: datetime) -> bool:
        """Whether `at` is `edgar.index_settle_days` past the quarter's Eastern end."""
        year, qtr = quarter
        end = datetime(year + qtr // 4, qtr % 4 * 3 + 1, 1, tzinfo=_EASTERN)
        return at >= end + timedelta(days=self._settings.edgar.index_settle_days)

    def _settled_before_restart(self, quarter: Quarter) -> bool:
        """Whether `quarter` settled before this source started, from `clock()` at
        construction (#3908): a rebuild's chunk clock runs later than the night's
        `now`, so it must not count the newest quarter as settled."""
        return self._settled(quarter, self._started_at)

    def _unstampable(self, quarter: Quarter, at: datetime) -> bool:
        """#2865: whether a fetch at `at` that lacks an accession of `quarter`
        settles it as unstampable: `edgar.unstampable_retry_days` past the
        quarter's settle (`_settled`). Before that the accession stays unstamped
        and is asked again, since SEC can serve a stamp after the settle."""
        retry = timedelta(days=self._settings.edgar.unstampable_retry_days)
        return self._settled(quarter, at - retry)

    # --- stamping -----------------------------------------------------------

    def _stamp(
        self, kept: Mapping[str, Mapping[str, tuple[UnstampedFiling, Quarter]]]
    ) -> dict[str, dict[str, SubmissionRecord]]:
        """Every kept CIK's stamps at once (`_stamp_each`, collected)."""
        return dict(self._stamp_each(kept))

    def _stamp_each(
        self, kept: Mapping[str, Mapping[str, tuple[UnstampedFiling, Quarter]]]
    ) -> Iterator[tuple[str, dict[str, SubmissionRecord]]]:
        """Each kept CIK with its stamps, the new ones fetched and cached.

        #2616: a CIK with nothing to stamp is yielded as soon as its stamps
        are read, so only the CIKs with a filing still to stamp (a night's
        new filings, in steady state) are held together while they are
        stamped; those are yielded last. The caller may drop a yielded CIK
        from `kept`; the CIKs are listed before the first is read."""
        stamps: dict[str, dict[str, SubmissionRecord]] = {}
        pending: dict[str, set[str]] = {}
        # #3911: an accession listed under several of the batch's CIKs (a Form 4
        # under its issuer and each owner) is stamped once; each CIK's stamp of
        # it is kept here as it is read or fetched, for the others to reuse.
        listed: Counter[str] = Counter(a for accessions in kept.values() for a in accessions)
        shared = {a for a, n in listed.items() if n > 1}
        del listed
        donors: dict[str, dict[str, SubmissionRecord]] = defaultdict(dict)
        for cik in list(kept):
            loaded = self._load_stamps(cik)
            for accession in shared.intersection(kept[cik]).intersection(loaded):
                donors[accession][cik] = loaded[accession]
            wanted = {a for a in kept[cik] if a not in loaded}
            if wanted:
                stamps[cik], pending[cik] = loaded, wanted
            else:
                yield cik, loaded
            del loaded
        unparsed: set[str] = set()
        edgar = self._settings.edgar
        if edgar.bulk_stamps_enabled and len(pending) > edgar.bulk_stamp_threshold_ciks:
            unparsed = self._stamp_bulk(pending, stamps)  # #1382: off by default
        for cik, wanted in pending.items():
            wanted.difference_update(stamps[cik])  # in place: `-=` with a keys view rebinds
        plan = self._stamp_fetch_plan(
            [(cik, wanted) for cik, wanted in pending.items() if wanted and cik not in unparsed],
            donors,
        )
        prefetch = _StampPrefetch(self, plan)
        try:
            yield from self._stamp_pending(
                kept, stamps, pending, unparsed, shared, donors, prefetch
            )
        finally:
            prefetch.close()

    def _stamp_pending(
        self,
        kept: Mapping[str, Mapping[str, tuple[UnstampedFiling, Quarter]]],
        stamps: dict[str, dict[str, SubmissionRecord]],
        pending: Mapping[str, set[str]],
        unparsed: AbstractSet[str],
        shared: set[str],
        donors: dict[str, dict[str, SubmissionRecord]],
        prefetch: _StampPrefetch,
    ) -> Iterator[tuple[str, dict[str, SubmissionRecord]]]:
        """`_stamp_each`'s fetch loop, one CIK at a time in `pending`'s order.
        `prefetch` keeps the next CIKs' raw fetches in flight (#3931); every
        answer is taken here, in this order, as the inline fetch's would be."""
        for cik, wanted in pending.items():
            if not wanted or cik in unparsed:
                continue  # #578: a recorded bad zip member is never topped up per CIK
            prefetch.reach(cik)
            reused = self._reused_stamps(cik, wanted, kept[cik], donors)
            new = dict(reused)
            wanted -= new.keys()
            if wanted:
                submissions = self._fetch_submissions(cik, wanted)
                fetched = {a: submissions.records[a] for a in wanted if a in submissions.records}
                for accession in wanted - fetched.keys():
                    if submissions.empty:
                        break  # #576: an empty answer proves nothing unstampable
                    row, quarter = kept[cik][accession]
                    if self._unstampable(quarter, submissions.fetched_at):
                        fetched[accession] = SubmissionRecord(accession, row.form, "", False, None)
                fetched = self._sgml_checked(cik, fetched)
                for accession in shared.intersection(fetched):
                    donors[accession][cik] = fetched[accession]
                new.update(fetched)
            if new:
                for record in new.values():
                    self._check_event_clock(cik, record)
                stamps[cik].update(new)
                # #3911: a reused record from an old-layout or unrefreshed donor
                # has no `items`; the file is left unrefreshed so `filing_events`
                # fills them from this CIK's payload, as it would its own.
                unknown_items = any(new[a].items is None for a in reused)
                self._save_stamps(
                    cik, stamps[cik], items_refreshed=False if unknown_items else None
                )
            prefetch.done(cik)
        prefetch.close()
        yield from stamps.items()

    def _donor_record(
        self,
        cik: str,
        accession: str,
        donors: Mapping[str, Mapping[str, SubmissionRecord]],
    ) -> SubmissionRecord | bool:
        """#3911's rule for one accession: the donor record `cik` would reuse,
        `False` when no other CIK holds it, `True` when they disagree (or one
        holds it unstampable). Counts nothing."""
        records = [r for c, r in sorted(donors.get(accession, {}).items()) if c != cik]
        if not records:
            return False
        if any(r.accepted_at is None for r in records) or (
            len({(r.form, r.accepted_at) for r in records}) > 1
        ):
            return True
        return records[0]

    def _stamp_fetch_plan(
        self,
        order: Sequence[tuple[str, AbstractSet[str]]],
        donors: Mapping[str, Mapping[str, SubmissionRecord]],
    ) -> list[tuple[str, frozenset[str] | None]]:
        """#3931: the CIKs whose submissions `_stamp_pending` will certainly ask,
        in its order, so a worker asking them early sends no extra request.

        A CIK is certain when one of its wanted accessions no earlier CIK of
        `order` wants and the donors already read cannot stamp (#3911): no
        fetch in this batch can add a donor for it first. Its anchor accession
        set (the second element) is given only when NO wanted accession is
        wanted earlier, so the set left after reuse is the one the main thread
        will have; otherwise `None` (its SGML header is asked inline). A CIK
        already memoised this run is skipped (the main thread asks nothing)."""
        if self._settings.edgar.stamp_fetch_workers <= 1:
            return []
        plan: list[tuple[str, frozenset[str] | None]] = []
        earlier: set[str] = set()
        for cik, wanted in order:
            left = frozenset(
                a
                for a in wanted
                if not isinstance(self._donor_record(cik, a, donors), SubmissionRecord)
            )
            certain = any(a not in earlier for a in left)
            clean = not (wanted & earlier)
            earlier.update(wanted)
            if certain and cik not in self._submissions:
                plan.append((cik, left if clean else None))
        return plan

    def _prefetched_or(self, key: tuple[str, ...], fetch: Callable[[], _T]) -> Callable[[], _T]:
        """#3931: the fetch for `key`, answered by its prefetched future when
        one was started and its outcome is the one this call would get
        (`_prefetch_reusable`); otherwise `fetch` itself, inline. A worker
        that skipped the request (`_NOT_PREFETCHED`) leaves it inline. A
        future refused by a rate-limit block first lets every other started
        fetch finish (a wait in progress ends), then asks inline, as #2932."""
        future = self._stamp_prefetch.pop(key, None)
        if future is None:
            return self._inline(fetch)
        if _prefetch_reusable(future):
            if future.exception() is None and future.result() is _NOT_PREFETCHED:
                return self._inline(fetch)

            def take() -> _T:
                return cast("_T", future.result())

            return take
        self._prefetch_wait()
        return self._inline(fetch)

    def _prefetch_wait(self) -> None:
        """#3931: wait for every started prefetch, slotted or orphaned."""
        wait_futures([*self._stamp_prefetch.values(), *self._stamp_orphans])
        self._stamp_orphans = [f for f in self._stamp_orphans if not f.done()]

    def _inline(self, fetch: Callable[[], _T]) -> Callable[[], _T]:
        """#3931: `fetch` on the main thread while workers may be running. A
        request refused unsent because a worker is waiting SEC's block out
        (`RateLimitRefusedError`) waits for every started prefetch (the wait
        ends with them) and is asked once more, as the one-at-a-time path
        would have sent it after the wait. With no prefetch running it is
        `fetch` itself."""
        if not self._stamp_pool_open:
            return fetch

        def guarded() -> _T:
            try:
                return fetch()
            except edgar_raw.RateLimitRefusedError:
                self._prefetch_wait()
                return fetch()

        return guarded

    def _prefetched_header(
        self, cik: str, accession: str, size: int, fetch: Callable[[], str]
    ) -> Callable[[], str]:
        """#3931: `fetch` for one SGML header, answered by `cik`'s prefetched
        anchor header when the worker read this very accession at this size,
        under `_prefetched_or`'s rule. Another accession or size leaves the
        prefetch for `_StampPrefetch.done` (counted unused there)."""
        key = ("header", cik)
        future = self._stamp_prefetch.get(key)
        if future is None or size != self._settings.edgar.header_bytes or future.cancelled():
            return self._inline(fetch)
        answer = future.result()
        if not isinstance(answer, _HeaderPrefetch) or answer.accession != accession:
            return self._inline(fetch)
        del self._stamp_prefetch[key]
        if answer.error is None:
            text = answer.text
            return lambda: text
        if not _error_reusable(answer.error):
            self._prefetch_wait()
            return self._inline(fetch)
        error = answer.error

        def raise_it() -> str:
            raise error

        return raise_it

    def _stamp_anchor(self, payload: Any, wanted: AbstractSet[str]) -> str | None:
        """#3931, on a worker: the accession whose SGML header `_sgml_checked`
        asks first for these `wanted` given this submissions `payload`, or
        `None` when that is not certain from the payload alone (the check
        off, an empty or unparseable payload, an older page still to read,
        nothing stamped). Pure: records nothing."""
        if not self._settings.edgar.stamp_sgml_check or _empty_object(payload):
            return None
        try:
            records, pages = reduce_submissions(payload)
        except Exception:  # the main thread's parse records it; no prefetch here
            return None
        if pages and not wanted <= records.keys():
            return None
        stamped = [
            records[a] for a in wanted if a in records and records[a].accepted_at is not None
        ]
        if not stamped:
            return None
        return max(stamped, key=lambda r: (r.accepted_at, r.accession)).accession

    def _prefetch_stamp_job(
        self,
        cik: str,
        anchors: frozenset[str] | None,
        submissions: Future[Any],
        header: Future[Any],
        skip: threading.Event,
    ) -> None:
        """#3931, on a worker: `cik`'s submissions payload into `submissions`
        and its first anchor header into `header`, raw (nothing counted,
        cached or recorded). Nothing is sent while SEC's rate-limit block is
        set (`_FetchDeferred`, asked again inline in order), nor once the main
        thread has finished `cik` (`skip`): both slots then hold
        `_NOT_PREFETCHED`. The slots are never cancelled; each always resolves."""
        submissions.set_running_or_notify_cancel()
        header.set_running_or_notify_cancel()
        if skip.is_set():
            submissions.set_result(_NOT_PREFETCHED)
            header.set_result(_NOT_PREFETCHED)
            return
        try:
            if edgar_raw.rate_limit_blocked():
                raise _FetchDeferred(cik)
            payload = edgar_raw.submissions(cik, settings=self._settings, client=self._client)
        except BaseException as error:  # handed to the main thread, raised in order there
            submissions.set_exception(error)
            header.set_result(_NOT_PREFETCHED)
            return
        submissions.set_result(payload)
        try:
            anchor = (
                None if anchors is None or payload is None else self._stamp_anchor(payload, anchors)
            )
        except BaseException:  # never leave the slot running: the main thread asks inline
            anchor = None
        if anchor is None or skip.is_set():
            header.set_result(_NOT_PREFETCHED)
            return
        try:
            if edgar_raw.rate_limit_blocked():
                raise _FetchDeferred(cik)
            text = edgar_raw.filing_sgml_header(
                cik,
                anchor,
                header_bytes=self._settings.edgar.header_bytes,
                settings=self._settings,
                client=self._client,
            )
        except BaseException as error:  # raised on the main thread only for this accession
            header.set_result(_HeaderPrefetch(anchor, "", error))
        else:
            header.set_result(_HeaderPrefetch(anchor, text, None))

    def _reused_stamps(
        self,
        cik: str,
        wanted: AbstractSet[str],
        rows: Mapping[str, tuple[UnstampedFiling, Quarter]],
        donors: Mapping[str, Mapping[str, SubmissionRecord]],
    ) -> dict[str, SubmissionRecord]:
        """#3911: `cik`'s stamps for `wanted` that another CIK of the batch
        already holds, with no request. An acceptance belongs to the accession:
        every CIK it is listed under reads the same submissions stamp and the
        same SGML header, so their checked stamps are one. Two cases differ from
        `cik`'s own fetch, neither earlier than the true acceptance: an accession
        `cik`'s own submissions do not list is stamped rather than left
        unstamped, and a donor cached on the API fallback (#1686, late or exact)
        passes its stamp on. A stamp is reused only
        when every other CIK's record of it is stamped (never an unstampable
        one, which says only that THAT CIK's submissions lacked it) and they
        agree on form and acceptance; any disagreement (counted) leaves the
        accession to `cik`'s own fetch. The donor's filing date, or the index
        row's for a record read from the cache (which never keeps it), goes on
        the record so `_check_event_clock` judges it as a fetched one."""
        reused: dict[str, SubmissionRecord] = {}
        for accession in sorted(wanted):
            record = self._donor_record(cik, accession, donors)
            if record is False:
                continue
            if record is True:
                self.stamp_reuse_conflicts += 1
                continue
            assert isinstance(record, SubmissionRecord)
            filed = record.filing_date or rows[accession][0].filed_on
            reused[accession] = replace(record, filing_date=filed)
        self.stamps_reused += len(reused)
        return reused

    def _sgml_checked(
        self, cik: str, new: Mapping[str, SubmissionRecord]
    ) -> dict[str, SubmissionRecord]:
        """#1494: `new` (a CIK's records about to be cached) with its stamps
        proven against the SGML header, the master acceptance.

        The newest stamped record is the anchor (the next one, up to
        `_SGML_ANCHORS`, when its header cannot be read). When the anchor's
        payload stamp equals its header's, the payload is trusted as it is.
        When it differs (SEC's API served stamps moved by New York's UTC offset
        in 2026-10, late; the zip's were early, #1382), every stamped record
        takes its own header's acceptance, and one whose header cannot be read
        is left out: not cached, not unstampable, asked again next run. When no
        anchor decides, the payload's stamps are kept (and the CIK counted)
        only if every anchor's header reads but carries no acceptance (pre-2001
        filings, where the payload is the only source); otherwise (a 404/410 or
        an unparseable header) every stamp is left out for this run. Any other
        HTTP error propagates, as on every EDGAR path. Unstampable records
        (`accepted_at` `None`) pass through untouched."""
        checked = dict(new)
        stamped = sorted(
            (r for r in new.values() if r.accepted_at is not None),
            key=lambda r: (r.accepted_at, r.accession),
            reverse=True,
        )
        if not self._settings.edgar.stamp_sgml_check or not stamped:
            return checked
        headers: dict[str, datetime | _HeaderMiss] = {}
        agrees: bool | None = None
        for record in stamped[:_SGML_ANCHORS]:
            truth = headers[record.accession] = self._header_acceptance(cik, record.accession)
            if isinstance(truth, datetime):
                agrees = truth == record.accepted_at
                break
        if agrees is None:
            if all(miss is _HeaderMiss.NO_ACCEPTANCE for miss in headers.values()):
                self.stamp_check_unread_ciks += 1
                return checked
            failed = any(miss is _HeaderMiss.FAILED for miss in headers.values())
            if not failed and self._unread_run_reached(cik):
                # #1686: the API stamp, which is late or exact (never earlier
                # than true) unless it is provably early (`_fallback_stamp`).
                for record in stamped:
                    checked[record.accession] = _fallback_stamp(record)
                self.stamps_api_fallback += len(stamped)
                self.stamp_fallback_ciks += 1
                return checked
            for record in stamped:
                del checked[record.accession]
                reason = headers.get(record.accession)
                self._count_sgml_miss(reason if isinstance(reason, _HeaderMiss) else None)
            return checked
        self._clear_unread_runs(cik)  # an anchor read: the run count restarts
        if agrees:
            return checked
        self.stamp_check_mismatched_ciks += 1
        for record in stamped:
            if record.accession in headers:
                truth = headers[record.accession]
            else:
                truth = self._header_acceptance(cik, record.accession)
            if isinstance(truth, datetime):
                checked[record.accession] = replace(record, accepted_at=truth)
                self.stamps_from_sgml += 1
            else:
                del checked[record.accession]
                self._count_sgml_miss(truth)
        return checked

    def _unread_path(self) -> Path:
        return self._cache / "sgml_unread" / "v1.json"

    def _unread_runs(self) -> dict[str, int]:
        try:
            data = json.loads(self._unread_path().read_bytes())
            return {str(cik): int(n) for cik, n in data.items()}
        except (OSError, ValueError, AttributeError, TypeError):
            return {}  # absent or unreadable: the count starts again

    def _unread_run_reached(self, cik: str) -> bool:
        """#1686: count this run (once per CIK per source) as one with no
        readable anchor and say whether the count reached
        `edgar.stamp_sgml_fallback_runs`."""
        runs = self._unread_runs()
        if cik not in self._unread_counted:
            self._unread_counted.add(cik)
            runs[cik] = runs.get(cik, 0) + 1
            edgar_raw.write_atomic(self._unread_path(), json.dumps(runs).encode("utf-8"))
        return runs.get(cik, 0) >= self._settings.edgar.stamp_sgml_fallback_runs

    def _clear_unread_runs(self, cik: str) -> None:
        runs = self._unread_runs()
        if runs.pop(cik, None) is not None:
            edgar_raw.write_atomic(self._unread_path(), json.dumps(runs).encode("utf-8"))

    def _count_sgml_miss(self, reason: _HeaderMiss | None) -> None:
        """Count a skipped stamp by whether its own header exceeded the cap."""
        if reason is _HeaderMiss.OVERLONG:
            self.stamps_sgml_overlong += 1
        else:
            self.stamps_sgml_unread += 1

    def _header_acceptance(self, cik: str, accession: str) -> datetime | _HeaderMiss:
        """`_header_acceptance_read` isolated per CIK (#3822): a 5xx past the
        retries or a timeout on one header is `_HeaderMiss.FAILED` (the stamp
        is left out and asked again next run; the CIK is fenced), never a
        failed run. A 403/429 block still propagates."""
        truth = self._isolated(
            cik, partial(self._header_acceptance_read, cik, accession), kind="cik"
        )
        return _HeaderMiss.FAILED if truth is None else truth

    def _header_acceptance_read(self, cik: str, accession: str) -> datetime | _HeaderMiss:
        """`accession`'s SGML acceptance (UTC), or why it is missing: a 404/410
        or an unparseable header (`UNREAD`), a header longer than
        `edgar.stamp_header_bytes` (`OVERLONG`), or a header with no acceptance
        (`NO_ACCEPTANCE`). A header cut before `</SEC-HEADER>` is asked once
        more with `edgar.stamp_header_bytes`. Any other HTTP error, and a
        tripped path-safety guard, propagate."""
        sizes = (self._settings.edgar.header_bytes, self._settings.edgar.stamp_header_bytes)
        for attempt, size in enumerate(sizes):
            try:
                text = self._sec_header(cik, accession, size)
                return sgml_acceptance(text, accession)
            except httpx.HTTPStatusError as error:
                if error.response.status_code not in (404, 410):
                    raise
                return _HeaderMiss.UNREAD
            except edgar_raw.InvalidFilingReferenceError:
                raise  # a path-safety guard is not a missing header (#275)
            except SgmlNoAcceptanceError:
                return _HeaderMiss.NO_ACCEPTANCE
            except SgmlTruncatedError:
                if attempt == len(sizes) - 1:
                    return (
                        _HeaderMiss.OVERLONG
                        if len(text.encode("utf-8")) >= size
                        else _HeaderMiss.UNREAD
                    )
                continue
            except ValueError:
                return _HeaderMiss.UNREAD
        return _HeaderMiss.UNREAD

    def _fetch_submissions(self, cik: str, wanted: set[str]) -> _Submissions:
        """`cik`'s submissions, memoised; older pages fetched while any of
        `wanted` is still missing.

        A payload or older page that does not parse is recorded on
        `.validation_failures` (#578 part 3) and lists nothing, like an
        empty answer (#576): paging stops and the memo is marked `empty`, so
        nothing it would stamp is cached as unstampable this run."""
        memo = self._submissions.get(cik)
        if memo is None:
            payload: Any
            try:
                ask: Callable[[], Any] = partial(
                    edgar_raw.submissions, cik, settings=self._settings, client=self._client
                )
                payload = self._isolated(
                    cik,
                    partial(
                        _answered,
                        self._prefetched_or(("submissions", cik), ask),
                        _label="submissions",
                    ),
                    kind="cik",
                    passthrough=_UNDECODABLE,
                )
                if payload is None:  # #3822: one CIK's 404/5xx/timeout: fenced, lists nothing
                    payload = _NOT_JSON
            except _UNDECODABLE as error:  # #578: a body that is not JSON
                self.validation_failures.record(_SUBMISSIONS_API, f"CIK{cik}.json", error)
                payload = _NOT_JSON
            if payload is _NOT_JSON:
                memo = self._submissions[cik] = _Submissions({}, [], self._now(), empty=True)
            elif _empty_object(payload):  # #576: SEC's "nothing here"; lists nothing
                self.submissions_api_empty += 1
                memo = self._submissions[cik] = _Submissions({}, [], self._now(), empty=True)
            else:
                parsed = self.validation_failures.collect(
                    _SUBMISSIONS_API, f"CIK{cik}.json", partial(reduce_submissions, payload)
                )
                records, pages = parsed if parsed is not None else ({}, [])
                memo = _Submissions(records, pages, self._now(), empty=parsed is None)
                self._submissions[cik] = memo
        while memo.pages and not wanted <= memo.records.keys():
            name = memo.pages.pop(0)
            try:
                ask_page: Callable[[], Any] = partial(
                    edgar_raw.submissions_page, name, settings=self._settings, client=self._client
                )
                page: Any = self._isolated(
                    cik,
                    partial(_answered, self._inline(ask_page), _label="submissions_page"),
                    kind="cik",
                    passthrough=_UNDECODABLE,
                )
                if page is None:  # #3822: fenced; lists nothing, as an unreadable page below
                    memo.pages.clear()
                    memo.empty = True
                    break
            except _UNDECODABLE as error:  # #578: recorded; lists nothing, as below
                self.validation_failures.record(_SUBMISSIONS_API, name, error)
                memo.pages.clear()
                memo.empty = True
                break
            if _empty_object(page):  # #576: lists nothing; stop paging
                self.submissions_api_empty += 1
                memo.pages.clear()
                memo.empty = True
                break
            older = self.validation_failures.collect(
                _SUBMISSIONS_API, name, partial(reduce_submissions, page)
            )
            if older is None:  # recorded: lists nothing, as above
                memo.pages.clear()
                memo.empty = True
                break
            memo.records.update(older[0])
        return memo

    def _stamp_bulk(
        self, pending: Mapping[str, set[str]], stamps: dict[str, dict[str, SubmissionRecord]]
    ) -> set[str]:
        """Stamp from `submissions.zip`; never marks anything unstampable (the
        zip trails the day's filings).

        A member (CIK payload or older page) that does not parse is recorded
        on `.validation_failures` (#578) and its CIK is returned: the CIK
        keeps no stamp from this zip and `_stamp` asks nothing of the per-CIK
        API for it, whose answer would likely share the shape (#599), so its
        rows stay unstamped this run and nothing is cached for it."""
        path = edgar_raw.bulk_submissions(settings=self._settings, client=self._client)
        unparsed: set[str] = set()
        with zipfile.ZipFile(path) as bulk:
            names = set(bulk.namelist())

            def member(
                name: str, absent: Callable[[Any], bool]
            ) -> tuple[dict[str, SubmissionRecord], list[str]] | bool:
                """`name`'s records and pages; `True` when `absent(payload)`
                (#566), `False` once recorded as unparsed."""

                def parse() -> tuple[dict[str, SubmissionRecord], list[str]] | bool:
                    payload = json.loads(bulk.read(name))
                    return True if absent(payload) else reduce_submissions(payload)

                parsed = self.validation_failures.collect("submissions.zip member", name, parse)
                return False if parsed is None else parsed

            for cik, wanted in pending.items():
                if f"CIK{cik}.json" not in names:
                    continue
                main = member(f"CIK{cik}.json", _keyless_member)
                if main is False:
                    unparsed.add(cik)
                    continue
                if main is True:  # #566: as if absent; stamped per CIK
                    self.submissions_bulk_empty += 1
                    continue
                records, pages = main
                for page in pages:
                    if wanted <= records.keys() or page not in names:
                        break
                    older = member(page, _empty_object)
                    if older is False:
                        unparsed.add(cik)
                        break
                    if older is True:
                        # #566: an empty page is absent; the per-CIK top-up
                        # in `_stamp` fetches it for what is still wanted.
                        self.submissions_bulk_empty += 1
                        break
                    records.update(older[0])
                if cik in unparsed:
                    continue
                new = {a: records[a] for a in wanted if a in records}
                if new:
                    for record in new.values():
                        self._check_event_clock(cik, record)
                    stamps[cik].update(new)
                    self._save_stamps(cik, stamps[cik])
        return unparsed

    def _stamps_path(self, cik: str) -> Path:
        return self._cache / "stamps" / f"v{PARSER_VERSION}" / f"{cik}.json"

    def sec_form_stamp(
        self, issuer_cik: str, accession: str, filed_date: date
    ) -> SubmissionRecord | None:
        """Look up an issuer accession in the checked stamp cache or its submissions.

        An unlisted accession has no stamp. Older pages are fetched only while
        it remains missing; the SGML anchor applies before a new stamp is cached.
        This is the issuer-stamp seam used by T307d's bulk route.
        """
        if not self._settings.events.sec_forms_enabled:
            return None
        self._maybe_use_stored_index()
        _validate_cik(issuer_cik)
        edgar_raw.validate_accession(accession)
        first_row = next(
            (
                row
                for row in self._index_for_cik(issuer_cik, first=True)
                if row.accession == accession
            ),
            None,
        )
        if self._index_conn is not None and first_row is None:
            pending = self._index_conn.execute(
                "SELECT filed_on FROM filing_index_pending "
                "WHERE cik = ? AND accession = ? AND listed_on <= ? AND listed_on >= ?",
                [
                    issuer_cik,
                    accession,
                    self._now().astimezone(_EASTERN).date(),
                    date(self._settings.edgar.index_first_year, 1, 1),
                ],
            ).fetchone()
            if pending is None:
                return None
            # The settle check dates a pending row by its first-known filed_on
            # (T323a), never by listed_on, which a quarterly file can set a
            # quarter early.
            filed_date = pending[0]
        if first_row is not None:
            filed_date = first_row.filed_on
        stamps = self._load_stamps(issuer_cik)
        if first_row is not None:
            record = stamps.get(accession)
            if record is None:
                submissions = self._fetch_submissions(issuer_cik, {accession})
                fetched = submissions.records.get(accession)
                if fetched is None:
                    return None
                record = self._sgml_checked(issuer_cik, {accession: fetched}).get(accession)
                if record is None:
                    return None
                stamps[accession] = record
                self._save_stamps(issuer_cik, stamps)
            return replace(
                record,
                form=first_row.form,
                accepted_at=first_row.accepted_at,
                filing_date=filed_date,
            )
        if accession not in stamps:
            submissions = self._fetch_submissions(issuer_cik, {accession})
            found = submissions.records.get(accession)
            if found is None:
                quarter = (filed_date.year, (filed_date.month - 1) // 3 + 1)
                if not submissions.empty and self._unstampable(quarter, submissions.fetched_at):
                    stamps[accession] = SubmissionRecord(accession, "", "", False, None)
                    self._save_stamps(issuer_cik, stamps)
                return None
            checked = self._sgml_checked(issuer_cik, {accession: found})
            if accession not in checked:
                return None
            stamps.update(checked)
            self._save_stamps(issuer_cik, stamps)
        record = stamps[accession]
        return replace(record, filing_date=filed_date) if record.accepted_at is not None else None

    def _sec_count(self, reason: str, accession: str) -> None:
        key = (reason, accession)
        if key not in self._sec_forms_counted:
            self._sec_forms_counted.add(key)
            self.sec_forms_counts[reason] += 1

    def _sec_identity_missing(self, accession: str) -> bool:
        path = self._cache / "sec_forms_identity" / f"v{SEC_FORMS_PARSER_VERSION}" / accession
        return path.exists()

    def _sec_mark_identity_missing(self, accession: str) -> None:
        path = self._cache / "sec_forms_identity" / f"v{SEC_FORMS_PARSER_VERSION}" / accession
        edgar_raw.write_atomic(path, b"missing")
        self._sec_count("identity_missing", accession)

    def _sec_xml(self, cik: str, record: SubmissionRecord) -> str:
        return edgar_raw.filing_xml(
            cik,
            record.accession,
            self._sec_xml_name(cik, record),
            settings=self._settings,
            client=self._client,
        )

    def _sec_xml_kept(self, cik: str, record: SubmissionRecord) -> edgar_raw.FetchedXml:
        """As `_sec_xml`, with the raw bytes for `form4_xml_keeper` (plan T348)."""
        return edgar_raw.fetch_filing_xml(
            cik,
            record.accession,
            self._sec_xml_name(cik, record),
            settings=self._settings,
            client=self._client,
        )

    def _sec_xml_name(self, cik: str, record: SubmissionRecord) -> str:
        filename = record.primary_document
        if not filename.lower().endswith(".xml"):
            names = edgar_raw.filing_index(
                cik, record.accession, settings=self._settings, client=self._client
            )
            xml_names = [name for name in names if name.lower().endswith(".xml")]
            if len(xml_names) != 1:
                raise ValueError(f"{record.accession}: no unique XML document")
            filename = xml_names[0]
        # The submissions primaryDocument can name an XSL-rendered copy. The
        # parser needs the root XML, as the other EDGAR document readers do.
        return re.sub(r"^xsl[^/]*/", "", filename)

    def _sec_13d_header(self, cik: str, accession: str) -> str:
        """Read an unstructured 13D header, retrying the larger SGML stamp cap."""
        sizes = dict.fromkeys(
            (self._settings.edgar.header_bytes, self._settings.edgar.stamp_header_bytes)
        )
        for size in sizes:
            document = self._sec_header(cik, accession, size)
            if "</SEC-HEADER>" in document:
                return document
        raise ValueError(f"{accession}: SGML header truncated at stamp_header_bytes")

    def _sec_parties_path(self, accession: str) -> Path:
        return (
            self._cache / "sec_forms_parties" / f"v{SEC_FORMS_PARSER_VERSION}" / f"{accession}.json"
        )

    def _sec_cached_parties(self, accession: str, form: str) -> FilingParties | None:
        try:
            data = json.loads(self._sec_parties_path(accession).read_bytes())
            if data["form"] != form:
                return None
            subjects, filers = data["subjects"], data["filers"]
            if (
                not subjects
                or not filers
                or not all(isinstance(c, str) for c in (*subjects, *filers))
            ):
                return None
            return FilingParties(tuple(subjects), tuple(filers))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _sec_save_parties(self, accession: str, form: str, parties: FilingParties) -> None:
        data = {"form": form, "subjects": parties.subject_ciks, "filers": parties.filer_ciks}
        edgar_raw.write_atomic(self._sec_parties_path(accession), json.dumps(data).encode("utf-8"))

    def _sec_stamped(self, cik: str, accession: str, filed_date: date) -> SubmissionRecord | None:
        record = self.sec_form_stamp(cik, accession, filed_date)
        if record is None or record.accepted_at is None:
            cached = self._load_stamps(cik).get(accession)
            self._sec_count(
                "unstampable" if cached is not None and cached.accepted_at is None else "unstamped",
                accession,
            )
            return None
        effective_date = record.filing_date if self._index_conn is not None else filed_date
        if clock_suspect(record.accepted_at, effective_date or filed_date):
            self._sec_count("clock_suspect", accession)
            return None
        if record.accepted_at > self._now():
            self._sec_count("not_yet_known", accession)
            return None
        return record

    def sec_form4_accession(
        self, issuer_cik: str, accession: str, filed_date: date
    ) -> SecFormFiling | None:
        """Fetch, parse and stamp exactly one Form 4 XML accession for T307d.

        This selects no accessions. The caller chooses the XML route first and
        writes the returned filing with `ingest.write_sec_form_accession`.
        """
        edgar_raw.validate_accession(accession)
        if not self._settings.events.sec_forms_enabled:
            return None
        if self._sec_identity_missing(accession):
            self._sec_count("identity_missing", accession)
            return None
        record = self._sec_stamped(issuer_cik, accession, filed_date)
        if (
            record is None
            or record.accepted_at is None
            or record.form not in ("4", "4/A")
            or record.form not in self._settings.events.sec_forms
        ):
            return None
        keeper = self.form4_xml_keeper
        xml: str | None
        if keeper is None:
            xml = self._guarded(accession, "4", partial(self._sec_xml, issuer_cik, record))
        else:
            fetched = self._guarded(accession, "4", partial(self._sec_xml_kept, issuer_cik, record))
            if fetched is not None:
                # Kept before parse (#2714 item 1), outside `_guarded`: a refused
                # archive write fails the run, never a skipped filing.
                keeper(accession, fetched)
            xml = None if fetched is None else fetched.text
        if xml is None:
            self._sec_count("fetch_failed", accession)
            return None
        try:
            parsed = parse_form4(xml)
        except ValueError:
            self._sec_mark_identity_missing(accession)
            return None
        if parsed.issuer_cik != issuer_cik:
            self._sec_count("issuer_mismatch", accession)
            return None
        key = ("form4_row_skipped", accession)
        if key not in self._sec_forms_counted:
            self._sec_forms_counted.add(key)
            self.sec_forms_counts["form4_row_skipped"] += parsed.skipped
        return SecFormFiling(
            accession,
            record.form,
            record.accepted_at,
            record.filing_date
            if self._index_conn is not None and record.filing_date
            else filed_date,
            (parsed.issuer_cik,),
            parsed.filer_ciks,
            parsed.transactions,
        )

    def sec_forms_13d(
        self,
        subjects: frozenset[str] | None = None,
        window: tuple[date, date | None] | None = None,
    ) -> list[SecFormFiling]:
        """Discover all 13D spellings, including filings under filer-only CIKs.

        The caller's subject set skips cached non-subjects before any request.
        Index CIKs never qualify a subject or create a security. `window`
        (`(since, until)`, filing dates, `until` inclusive or open) bounds the
        scan to the current filings (#4096); never earlier than
        `events.sec_forms_backfill_start`. Without it the scan is the full
        history from that start.
        """
        if not self._settings.events.sec_forms_enabled:
            return []
        self._sec_forms_request_active = True
        try:
            with edgar_raw.observe_retries(self._sec_retry):
                return self._sec_forms_13d_impl(subjects, window)
        finally:
            self._sec_forms_request_active = False

    def _sec_retry(self) -> None:
        self.sec_forms_requests["retries_backoffs"] += 1

    def _sec_forms_13d_impl(
        self, subjects: frozenset[str] | None, window: tuple[date, date | None] | None
    ) -> list[SecFormFiling]:
        self._maybe_use_stored_index()
        floor = self._settings.events.sec_forms_backfill_start
        until: date | None = None
        if window is not None:
            floor, until = max(floor, window[0]), window[1]
        start = (
            max(
                self._settings.edgar.index_first_year,
                floor.year,
            ),
            1 if window is None else (floor.month - 1) // 3 + 1,
        )
        last = quarter_of(self._now())
        quarters = [
            (y, q)
            for y in range(start[0], last[0] + 1)
            for q in range(1, 5)
            if start <= (y, q) <= last
        ]
        wanted = frozenset(self._settings.events.sec_forms) & frozenset(
            {"SC 13D", "SC 13D/A", "SCHEDULE 13D", "SCHEDULE 13D/A"}
        )
        accessions: dict[str, UnstampedFiling] = {}
        if self._index_conn is not None:
            accessions = first_per_accession(self._stored_13d_rows(wanted))
        else:
            for _, row in self._rows(quarters, last):
                if (
                    row.form in wanted
                    and row.filed_on >= self._settings.events.sec_forms_backfill_start
                ):
                    accessions.setdefault(row.accession, row)
        if window is not None:
            accessions = {
                accession: row
                for accession, row in accessions.items()
                if row.filed_on >= floor and (until is None or row.filed_on <= until)
            }
        result: list[SecFormFiling] = []
        for position, (accession, row) in enumerate(accessions.items()):
            if self.sec_forms_tick is not None:
                self.sec_forms_tick(position, len(accessions))
            if self._sec_identity_missing(accession):
                self._sec_count("identity_missing", accession)
                continue
            parties = self._sec_cached_parties(accession, row.form)
            if (
                parties is not None
                and subjects is not None
                and not subjects.intersection(parties.subject_ciks)
            ):
                continue
            if parties is None and row.form.startswith("SC "):
                document = self._guarded(
                    accession,
                    row.form.removesuffix("/A"),
                    partial(self._sec_13d_header, row.cik, accession),
                )
                if document is None:
                    self._sec_count("fetch_failed", accession)
                    continue
                try:
                    parties = parse_sgml_13d_parties(document, accession)
                except ValueError:
                    self._sec_mark_identity_missing(accession)
                    continue
                self._sec_save_parties(accession, row.form, parties)
                if subjects is not None and not subjects.intersection(parties.subject_ciks):
                    continue
            record = self._sec_stamped(row.cik, accession, row.filed_on)
            if record is None or record.accepted_at is None:
                continue
            if record.form != row.form:
                self._sec_count("form_mismatch", accession)
                continue
            parties = self._sec_cached_parties(accession, row.form)
            if parties is None:
                if row.form.startswith("SC "):
                    fetch = partial(self._sec_13d_header, row.cik, accession)
                else:
                    fetch = partial(self._sec_xml, row.cik, record)
                document = self._guarded(accession, row.form.removesuffix("/A"), fetch)
                if document is None:
                    self._sec_count("fetch_failed", accession)
                    continue
                try:
                    parties = (
                        parse_sgml_13d_parties(document, accession)
                        if row.form.startswith("SC ")
                        else parse_schedule_13d_xml(document)
                    )
                except ValueError:
                    self._sec_mark_identity_missing(accession)
                    continue
                self._sec_save_parties(accession, row.form, parties)
            if subjects is not None and not subjects.intersection(parties.subject_ciks):
                continue
            result.append(
                SecFormFiling(
                    accession,
                    row.form,
                    record.accepted_at,
                    row.filed_on,
                    parties.subject_ciks,
                    parties.filer_ciks,
                )
            )
        return sorted(result, key=lambda filing: (filing.accepted_at, filing.accession))

    def _load_stamps(self, cik: str) -> dict[str, SubmissionRecord]:
        """`cik`'s stamps in either layout (module docstring, "Stamps layout");
        `{}` for an absent, truncated or unknown file. Records the file's
        `items_refreshed` flag for `_save_stamps` (`True` with no file).
        The last file parsed is kept (#2632), so consecutive reads of one CIK
        parse it once; each read returns its own dict, and a write drops it."""
        memo = self._stamps_memo
        path = self._stamps_path(cik)
        try:
            stat = path.stat()
        except OSError:
            self._stamps_memo = None
            self._items_refreshed.pop(cik, None)
            return {}
        if memo is not None and memo[0] == cik and memo[3:] == (stat.st_mtime_ns, stat.st_size):
            self._items_refreshed[cik] = memo[2]
            return dict(memo[1])
        try:
            data = json.loads(path.read_bytes())
            if data["version"] != PARSER_VERSION or data["cik"] != cik:
                raise ValueError("another version or CIK")
            layout = data.get("layout", _OLD_STAMPS_LAYOUT)
            if layout == _OLD_STAMPS_LAYOUT:
                rows = [(*row, None) for row in data["records"].values()]
                refreshed = False
            elif layout == STAMPS_LAYOUT:
                rows = list(data["records"].values())
                refreshed = data["items_refreshed"]
                if not isinstance(refreshed, bool):
                    raise TypeError("items_refreshed")
            else:
                raise ValueError(f"stamps layout {layout!r}")
            records = {}
            for accession, (form, doc, ixbrl, at, items) in zip(data["records"], rows, strict=True):
                if items is not None and not isinstance(items, str):
                    raise TypeError("items")
                records[accession] = SubmissionRecord(
                    accession,
                    form,
                    doc,
                    ixbrl,
                    ensure_tz_aware_utc(datetime.fromisoformat(at), field_name="stamp")
                    if at
                    else None,
                    items,
                )
        except (OSError, ValueError, KeyError, TypeError):
            self._items_refreshed.pop(cik, None)
            return {}  # absent, truncated or another layout: stamp again
        self._items_refreshed[cik] = refreshed
        self._stamps_memo = (cik, dict(records), refreshed, stat.st_mtime_ns, stat.st_size)
        return records

    def _save_stamps(
        self,
        cik: str,
        records: Mapping[str, SubmissionRecord],
        *,
        items_refreshed: bool | None = None,
    ) -> None:
        """Write `cik`'s stamps in `STAMPS_LAYOUT`. `items_refreshed` defaults
        to the flag `_load_stamps` last read for the CIK (`True` if none), so
        a stamping pass never marks an old-layout file refreshed."""
        if self._stamps_memo is not None and self._stamps_memo[0] == cik:
            self._stamps_memo = None
        if items_refreshed is None:
            items_refreshed = self._items_refreshed.get(cik, True)
        data = {
            "version": PARSER_VERSION,
            "layout": STAMPS_LAYOUT,
            "cik": cik,
            "items_refreshed": items_refreshed,
            "records": {
                r.accession: [
                    r.form,
                    r.primary_document,
                    r.inline_xbrl,
                    r.accepted_at.isoformat() if r.accepted_at else None,
                    r.items,
                ]
                for r in records.values()
            },
        }
        edgar_raw.write_atomic(self._stamps_path(cik), json.dumps(data).encode("utf-8"))
        self._items_refreshed[cik] = items_refreshed

    # --- filing events (T164c, #1358) ----------------------------------------

    def _check_event_clock(self, cik: str, record: SubmissionRecord) -> None:
        self._maybe_use_stored_index()
        if self._index_conn is not None:
            first_row = next(
                (
                    row
                    for row in self._index_for_cik(cik, first=True)
                    if row.accession == record.accession
                ),
                None,
            )
            if first_row is not None:
                record = replace(
                    record, accepted_at=first_row.accepted_at, filing_date=first_row.filed_on
                )
        key = (cik, record.accession)
        if (
            record.form in self._event_forms
            and record.accepted_at is not None
            and record.filing_date is not None
            and key not in self._clock_suspect_seen
            and clock_suspect(record.accepted_at, record.filing_date)
        ):
            self._clock_suspect_seen.add(key)
            self.filing_events_clock_suspect += 1
            self.filing_events_clock_suspect_accessions.append(record.accession)

    def filing_events(self, cik: str) -> list[FilingEvent]:
        """One `FilingEvent` per stamped accession of `cik` whose form is in
        `event_forms` and whose `items` is known, sorted by `accepted_at`,
        then accession (module docstring, "Stamps layout and `items`").

        The ingest asks this only while `edgar.filing_events_enabled` is on
        (T164e). The first ask for a CIK whose stamps are not yet refreshed
        re-reads its submissions once and writes `items` only; a CIK with no
        stamps file is never fetched here (only the stamping paths stamp).
        Counts: `.filing_events_unstamped` (event-form sentinels with no
        acceptance) and `.filing_events_items_missing` (stamped event-form
        accessions whose `items` is still unknown after the refresh, a
        terminal state), each CIK counted once per instance, once refreshed."""
        _validate_cik(cik)
        stamps = self._read_stamps(cik)
        if stamps and not self._items_refreshed.get(cik, True):
            self._refresh_items(cik, self._load_stamps(cik))
            stamps = self._read_stamps(cik)
        refreshed = self._items_refreshed.get(cik, True)
        events: list[FilingEvent] = []
        unstamped = missing = 0
        for record in stamps.values():
            if record.form not in self._event_forms:
                continue
            if record.accepted_at is None:
                unstamped += 1
            elif record.items is None:
                missing += 1 if refreshed else 0
            else:
                events.append(
                    FilingEvent(
                        cik, record.accession, record.form, record.items, record.accepted_at
                    )
                )
        if refreshed and cik not in self._events_counted:
            self._events_counted.add(cik)
            self.filing_events_unstamped += unstamped
            self.filing_events_items_missing += missing
        events.sort(key=lambda e: (e.accepted_at, e.accession))
        return events

    def _refresh_items(
        self, cik: str, stamps: dict[str, SubmissionRecord]
    ) -> dict[str, SubmissionRecord]:
        """Fill `items` for `cik`'s stamped accessions from one re-read of its
        submissions, touching nothing else, and mark the file refreshed once
        the read is complete (module docstring). A read that fails or answers
        nothing leaves the file as it is; a cached zip that lacks a wanted
        accession (it trails the stamps) fills what it has and leaves the
        flag `false`, so the refresh is tried again on a later ask."""
        wanted = {a for a, r in stamps.items() if r.items is None and r.accepted_at is not None}
        if wanted:
            read = self._items_source(cik, wanted)
            if read is None:
                return stamps
            payload, complete = read
        else:
            payload, complete = {}, True  # only sentinels: nothing to read
        filled = dict(stamps)
        for accession, new_record in payload.items():
            stamped = stamps.get(accession)
            if stamped is not None:
                self._check_event_clock(cik, replace(stamped, filing_date=new_record.filing_date))
        for accession in wanted:
            fresh = payload.get(accession)
            if fresh is not None and fresh.items is not None:
                filled[accession] = replace(stamps[accession], items=fresh.items)
        if complete or filled != stamps:
            self._save_stamps(cik, filled, items_refreshed=complete)
        return filled

    def _items_source(
        self, cik: str, wanted: set[str]
    ) -> tuple[dict[str, SubmissionRecord], bool] | None:
        """`cik`'s submission records for the refresh and whether the read is
        complete, or `None` when nothing usable was read. Under `reuse_cached`
        the cached `submissions.zip` member and its older pages (no request),
        complete only when every one of `wanted` is found; otherwise the
        per-CIK API, complete once every page it needed was read."""
        if not self._reuse_cached:
            submissions = self._fetch_submissions(cik, wanted)
            return None if submissions.empty else (submissions.records, True)
        path = self._cache / "bulk" / "submissions.zip"
        try:
            bulk = zipfile.ZipFile(path)
        except (OSError, zipfile.BadZipFile) as error:
            raise zipfile.BadZipFile(
                f"{path}: reuse_cached needs a submissions.zip that opens as a zip: {error}"
            ) from error
        with bulk:
            names = set(bulk.namelist())

            def member(
                name: str, absent: Callable[[Any], bool]
            ) -> tuple[dict[str, SubmissionRecord], list[str]] | bool:
                """As `_stamp_bulk`'s: `True` when `absent(payload)` (#566),
                `False` once recorded as unparsed (#578)."""

                def parse() -> tuple[dict[str, SubmissionRecord], list[str]] | bool:
                    payload = json.loads(bulk.read(name))
                    return True if absent(payload) else reduce_submissions(payload)

                parsed = self.validation_failures.collect("submissions.zip member", name, parse)
                return False if parsed is None else parsed

            name = f"CIK{cik}.json"
            if name not in names:
                return None
            main = member(name, _keyless_member)
            if main is True:
                self.submissions_bulk_empty += 1
            if isinstance(main, bool):
                return None
            records, pages = main
            for page in pages:
                if wanted <= records.keys() or page not in names:
                    break
                older = member(page, _empty_object)
                if older is True:
                    self.submissions_bulk_empty += 1
                if isinstance(older, bool):
                    break
                records.update(older[0])
            return records, wanted <= records.keys()

    # --- the companies snapshot ---------------------------------------------

    def companies_snapshot(self) -> list[CompanySnapshotEntry]:
        """`company_tickers_exchange.json`, known at the clock read after the
        response arrived."""
        payload = edgar_raw.company_tickers(settings=self._settings, client=self._client)
        entries = parse_company_tickers(payload, self._now())
        return sorted(entries, key=lambda e: (e.fetched_at, e.ticker, e.cik))

    # --- FSN data sets (T11c) -------------------------------------------------

    def _ensure_fsn(self) -> None:
        """Runs once per instance, on the first `cover_pages`, `facts` or
        `filing_headers` call (T11d/T11e wire those in); raises if
        `filing_index` has not run yet.

        Extracts every FSN period from `edgar.fsn_first_year` with no
        extraction cache yet, oldest first, keeping every accession whose
        base form is in `edgar.cover_page_forms` or `edgar.header_forms`. The
        issuer filter is never applied here, so a CIK that becomes an
        issuer later keeps its earlier rows.

        Kept rows are regrouped into per-CIK cache files
        (`edgar.cache_dir/fsn/v{FSN_VERSION}/{cik}.json`), like the stamps
        cache. Each extracted period gets a manifest recording the zip's
        content hash, its validators, the accessions extracted and the
        accessions that failed extraction (error class, base form,
        `accepted: False`), and `committed: False` until T11f's
        `record_failures()` sets it. An accession seen in two periods keeps
        the first extracted; the duplicate is counted on `.fsn_duplicates`.
        A period is re-extracted only when `FSN_VERSION` changes. Once a
        period fails whole (recorded on `.validation_failures`, #578), the
        later periods of the pass are extracted but write no manifest or
        cache (#868): otherwise a later period would claim an accession the
        failed one shares, and keep it after the failed one is repaired.

        For periods already extracted (a manifest exists) and still listed
        on the data-set page, one `HEAD` compares their validators with the
        manifest: a change is a re-issue, a cached period no longer listed
        is a roll-up; both are counted on `.fsn_reissued` and never
        re-extracted. A period with no usable validator (the `HEAD` fails, or
        neither run has an `ETag` or `Last-Modified`) is counted on
        `.fsn_reissue_undetected`, so the run message says its re-issues went
        unchecked; it is never counted as a re-issue.
        """
        if self._fsn_ready:
            return
        if self._statement_backfill:
            self._load_cached_fsn()  # #2872: no listing, HEAD or extraction
            self._fsn_ready = True
            return
        if not self._filing_index_ran:
            raise RuntimeError("_ensure_fsn: filing_index() must run first")
        self.fsn_duplicates = 0
        self.fsn_reissued = 0
        self.fsn_reissue_undetected = 0
        self.fsn_incomplete_listings = 0
        self.fsn_exchange_axis_mismatch = 0
        self.fsn_missing = 0
        self._fsn_extraction_failures_this_run = 0
        self._fsn_unwritten_periods = []

        all_periods = edgar_raw.fsn_periods(settings=self._settings, client=self._client)
        listed = set(all_periods)
        wanted = [
            p
            for p in all_periods
            if edgar_raw.fsn_period_year(p) >= self._settings.edgar.fsn_first_year
        ]

        known_accessions: set[str] = set()
        to_extract: list[str] = []
        for period in wanted:
            manifest = self._load_fsn_manifest(period)
            if manifest is None:
                to_extract.append(period)
            else:
                known_accessions.update(manifest["accessions_extracted"])

        kept_forms = {*self._settings.edgar.cover_page_forms, *self._settings.edgar.header_forms}
        persist = True
        for period in to_extract:
            # #868: after a period fails whole, the later periods of this pass
            # are still extracted (every failure shows in one pass, #578) but
            # write nothing, so none claims an accession the failed period
            # shares; the gate fails the run, and the next run extracts them.
            persist = self._extract_fsn_period(
                period, kept_forms, known_accessions, persist=persist
            )

        for period in self._cached_fsn_periods():
            if edgar_raw.fsn_period_year(period) < self._settings.edgar.fsn_first_year:
                continue
            if period in to_extract:
                continue
            if period not in listed:
                self.fsn_reissued += 1  # rolled up: cached but no longer listed
                continue
            manifest = self._load_fsn_manifest(period)
            if manifest is None:
                continue
            try:
                headers = edgar_raw.fsn_validators(
                    period, settings=self._settings, client=self._client
                )
            except (httpx.HTTPError, edgar_raw.RetryAfterTooLargeError):
                # HTTP status or network failure: unchecked this run, never
                # fatal. A missing User-Agent (EdgarCredentialsError) still raises.
                self.fsn_reissue_undetected += 1
                continue
            now, then = _fsn_validators_dict(headers), manifest.get("validators") or {}
            if not _usable_validators(now) or not _usable_validators(then):
                self.fsn_reissue_undetected += 1
            elif now != then:
                self.fsn_reissued += 1  # re-issued: same period, new content

        self._load_cached_fsn()
        self._fsn_ready = True

    def _load_cached_fsn(self) -> None:
        """The failed and extracted accessions and the loaded periods, from
        the cached manifests from `edgar.fsn_first_year` on (no request)."""
        failed: set[str] = set()
        extracted: set[str] = set()
        loaded: list[str] = []
        for period in self._cached_fsn_periods():
            if edgar_raw.fsn_period_year(period) < self._settings.edgar.fsn_first_year:
                continue
            manifest = self._load_fsn_manifest(period)
            if manifest is not None:
                failed.update(f["accession"] for f in manifest.get("accessions_failed", []))
                extracted.update(manifest.get("accessions_extracted", []))
                loaded.append(period)
        self._fsn_failed_accessions = frozenset(failed)
        self._fsn_extracted_accessions = frozenset(extracted)
        self._fsn_loaded_periods = tuple(loaded)

    def _extract_fsn_period(
        self, period: str, kept_forms: set[str], known_accessions: set[str], *, persist: bool
    ) -> bool:
        """Extract one FSN period. When `persist` is `False` (an earlier
        period of the pass failed whole, #868), the period is only downloaded
        and parsed, so a whole-period failure is still recorded, and nothing
        else happens: no accession is claimed, no counter moves, no cache row
        or manifest is written (the period only counts toward where the lag
        window starts, `_lag_window_start`). Returns `False` once a period has failed
        whole (this one, or an earlier one), else `True`."""
        zip_path, headers = edgar_raw.fsn_zip(period, settings=self._settings, client=self._client)
        with zip_path.open("rb") as zip_file:  # streamed: FSN zips reach hundreds of MB
            content_hash = hashlib.file_digest(zip_file, "sha256").hexdigest()
        extract_dir = self._cache / "fsn" / "_extract" / period
        try:
            members = _fsn_extract(zip_path, extract_dir)
            sub_rows = _fsn_rows(members["sub.tsv"], ("adsh", "cik", "sic", "form"))
            num_rows = _fsn_rows(
                members["num.tsv"],
                ("adsh", "tag", "ddate", "dimh", "dimn", "coreg", "value"),
                where=f"tag = '{_FSN_SHARES_TAG}'",
            )
            listing_tags = ", ".join(f"'{tag}'" for tag in _FSN_LISTING_TAGS)
            txt_rows = _fsn_rows(
                members["txt.tsv"],
                ("adsh", "tag", "dimh", "dimn", "coreg", "value"),
                where=f"tag IN ({listing_tags})",
                free_text="value",
            )
            # Only the dimensions a kept row uses: a quarterly dim.tsv is
            # millions of rows, the largest part of peak memory otherwise.
            dimhashes = sorted(
                {str(row["dimh"]) for row in (*num_rows, *txt_rows) if row.get("dimh")}
            )
            dim_rows = (
                _fsn_rows(
                    members["dim.tsv"],
                    ("dimhash", "segments"),
                    where="dimhash IN (SELECT unnest(?))",
                    params=[dimhashes],
                    free_text="segments",
                )
                if dimhashes
                else []
            )
            parsed = parse_fsn(
                sub_rows,
                num_rows,
                txt_rows,
                dim_rows,
                exchange_axis=self._settings.edgar.exchange_axis_listings,
                split_contexts=self._settings.edgar.cover_split_contexts,
            )
        except _FSN_PARSE_ERRORS as error:
            # #578: the period is absent for this run (no manifest, so the
            # next run downloads and extracts it again); `record` re-raises
            # a tripped path-safety guard.
            self.validation_failures.record("FSN period", period, error)
            return False
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)
            zip_path.unlink(missing_ok=True)  # the zip is deleted after extraction

        if not persist:
            # parsed only to record a whole-period failure (#868)
            self._fsn_unwritten_periods.append(period)
            return False
        form_by_accession = {str(row["adsh"]): str(row["form"]) for row in sub_rows}
        per_cik_new: dict[str, dict[str, FsnFiling]] = {}
        served: list[str] = []
        incomplete = mismatched = 0
        for record in parsed.records:
            if record.accession in known_accessions:
                self.fsn_duplicates += 1
                continue
            known_accessions.add(record.accession)
            if record.form.removesuffix("/A") in kept_forms:
                per_cik_new.setdefault(record.cik, {})[record.accession] = record
                served.append(record.accession)
                incomplete += record.incomplete_listings
                mismatched += record.exchange_axis_mismatch
        self.fsn_incomplete_listings += incomplete
        self.fsn_exchange_axis_mismatch += mismatched
        for cik, records in per_cik_new.items():
            existing = self._load_fsn_cache(cik, strict=True)
            existing.update(records)
            self._save_fsn_cache(cik, existing)

        accessions_failed = [
            {
                "accession": f.accession,
                "error_class": f.error_class,
                "base_form": form_by_accession.get(f.accession, "").removesuffix("/A"),
                # P4 (#610): the message, so a failed run is diagnosed from disk
                "message": self._stored_message(f.error),
                "accepted": False,
            }
            for f in parsed.failures
            # only forms this adapter serves count toward T11h's failure policy
            if form_by_accession.get(f.accession, "").removesuffix("/A") in kept_forms
        ]
        manifest = {
            "version": FSN_VERSION,
            "period": period,
            "content_hash": content_hash,
            "validators": _fsn_validators_dict(headers),
            "accessions_extracted": sorted({r.accession for r in parsed.records}),
            # T11f: served-form accessions (the failure-share denominator with
            # `accessions_failed`) and the period's skipped incomplete listings.
            "accessions_served": sorted(served),
            "incomplete_listings": incomplete,
            "accessions_failed": accessions_failed,
            "committed": False,
        }
        self._save_fsn_manifest(period, manifest)
        # T11h: an FSN accession whose rows failed extraction counts on
        # `.failed_filings`, never quarantined, retried only when FSN_VERSION
        # changes (the zip is gone).
        self._fsn_extraction_failures_this_run += len(accessions_failed)
        self._update_failed_filings_count()
        return True

    def _fsn_root(self) -> Path:
        return self._cache / "fsn" / f"v{FSN_VERSION}"

    def _fsn_cache_path(self, cik: str) -> Path:
        return self._fsn_root() / f"{cik}.json"

    def _load_fsn_cache(self, cik: str, *, strict: bool = False) -> dict[str, FsnFiling]:
        """The CIK's cached FSN records; `{}` when there is no file. A file
        that exists but does not load reads as `{}` too, unless `strict`: the
        extraction path must not overwrite it, since its periods have
        manifests and would never be extracted again."""
        path = self._fsn_cache_path(cik)
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_bytes())
            if not isinstance(data, dict):
                raise TypeError("not an object")
            if data.get("version") != FSN_VERSION or data.get("cik") != cik:
                raise ValueError("another version or CIK")
            return {
                accession: _fsn_filing_from_json(accession, cik, record)
                for accession, record in data["records"].items()
            }
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if strict:
                raise ValueError(
                    f"FSN cache {path} is unreadable ({type(exc).__name__}); delete it and "
                    f"every manifest under {self._fsn_root() / 'manifests'} to re-extract"
                ) from exc
            return {}

    def _save_fsn_cache(self, cik: str, records: Mapping[str, FsnFiling]) -> None:
        data = {
            "version": FSN_VERSION,
            "cik": cik,
            "records": {accession: _fsn_filing_to_json(r) for accession, r in records.items()},
        }
        edgar_raw.write_atomic(self._fsn_cache_path(cik), json.dumps(data).encode("utf-8"))

    def _fsn_manifest_path(self, period: str) -> Path:
        return self._fsn_root() / "manifests" / f"{period}.json"

    def _load_fsn_manifest(self, period: str) -> dict[str, Any] | None:
        try:
            data = json.loads(self._fsn_manifest_path(period).read_bytes())
            if not isinstance(data, dict):
                return None
            if data.get("version") != FSN_VERSION or data.get("period") != period:
                return None
            return data
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None  # absent, truncated or another layout: extract again

    def _save_fsn_manifest(self, period: str, manifest: dict[str, Any]) -> None:
        edgar_raw.write_atomic(
            self._fsn_manifest_path(period), json.dumps(manifest).encode("utf-8")
        )

    def _cached_fsn_periods(self) -> list[str]:
        try:
            stems = [path.stem for path in (self._fsn_root() / "manifests").glob("*.json")]
            return [stem for stem in stems if edgar_raw.is_fsn_period(stem)]
        except OSError:
            return []

    def _lag_window_start(self) -> datetime:
        """The first day (Eastern midnight, as UTC) of the newest cached FSN
        period at or after `edgar.fsn_first_year`, or of a newer one this
        pass parsed but did not write after an earlier period failed whole
        (#868: otherwise every filing since the last written period would be
        fetched one by one on a run the gate fails anyway). With no such
        period (e.g. `fsn_first_year` past the newest listed period) it
        raises rather than treating all history as the lag window."""
        # in range, and the manifest loads; or parsed but unwritten (#868)
        periods = (*self._fsn_loaded_periods, *self._fsn_unwritten_periods)
        if not periods:
            # Fail closed: "everything is inside the lag window" would request
            # a header for every 8-K and 10-Q since 1993 (#249 safety review).
            raise RuntimeError(
                "no cached FSN period at or after edgar.fsn_first_year="
                f"{self._settings.edgar.fsn_first_year}; is it later than the newest period?"
            )
        newest = max(periods, key=_fsn_period_sort_key)
        start = _fsn_period_start(newest)
        return datetime(start.year, start.month, start.day, tzinfo=_EASTERN).astimezone(UTC)

    # --- cover pages and headers from FSN (T11d) -----------------------------

    def cover_pages(self, cik: str) -> list[CoverPage]:
        """FSN cover pages of `cik` (stamped at read time), plus a per-document
        parse for lag-window accessions FSN does not (yet) hold. See the
        module docstring's "Cover pages and headers" section."""
        pages = [
            CoverPage(cik, record.accession, record.accepted_at, payload.listings)
            for record, payload in self._cover_sources(cik, self._read_stamps(cik))
            if record.accepted_at is not None
        ]
        pages.sort(key=lambda p: (p.accepted_at, p.accession))
        return pages

    def _cover_sources(
        self, cik: str, stamps: Mapping[str, SubmissionRecord], *, count_missing: bool = True
    ) -> Iterator[tuple[SubmissionRecord, _CachedCoverPage | FsnFiling]]:
        """The one precedence walk behind `cover_pages` and `facts`: for each
        stamped cover-form accession of `cik`, its per-document cache entry
        when present (a co-registrant's copy of another entity's page is
        skipped), else its FSN row, else a lag-window per-document parse; an
        older accession absent from FSN is counted on `.fsn_missing` once,
        by `cover_pages` (`count_missing=False` for `facts`). This method
        runs for both `cover_pages` and `facts` (T11h): an accession already
        failed earlier this run is not fetched twice, and quarantine is
        counted only once, on the `cover_pages` pass."""
        self._ensure_fsn()
        fsn_cache = self._load_fsn_cache(cik)
        cover_forms = set(self._settings.edgar.cover_page_forms)
        lag_start = self._lag_window_start()
        for accession, record in stamps.items():
            if record.accepted_at is None:
                continue  # unstampable: already reported on .unstamped_filings
            if record.form.removesuffix("/A") not in cover_forms:
                continue
            cached = self._load_cover_cache(accession)
            if cached is not None:
                self._note_cache_hit(accession)  # #610 policy 1, #3259
                if cached.entity_cik == cik:  # else a co-registrant's copy: not its page
                    yield record, cached
                continue
            fsn_filing = fsn_cache.get(accession)
            if fsn_filing is not None:
                self._succeeded_this_run.add(accession)  # #3259: an FSN row is a parse too
                yield record, fsn_filing
                continue
            if accession in self._fsn_extracted_accessions:
                continue  # FSN holds it under the filer's CIK: this CIK is a co-registrant
            if not record.inline_xbrl:
                continue
            if record.accepted_at >= lag_start:
                if accession in self._pending_failures:
                    continue  # failed earlier this run (cover_pages, then facts): never twice
                if self._is_quarantined(accession):
                    self._quarantined_this_run.add(accession)
                    if count_missing:  # count once per run, on the cover_pages pass
                        self.quarantined += 1
                    continue
                base_form = record.form.removesuffix("/A")
                fetch: Callable[[], CoverPageParse] = partial(
                    self._fetch_cover_page,
                    cik,
                    accession,
                    record.primary_document,
                    record.accepted_at,
                )
                parsed = self._guarded(accession, base_form, fetch)
                if parsed is not None and parsed.cover.cik == cik:  # a combined filing names one
                    yield record, _CachedCoverPage(cik, parsed.cover.listings, _strip(parsed.facts))
            elif count_missing and accession not in self._fsn_failed_accessions:
                self.fsn_missing += 1

    def _fetch_cover_page(
        self, cik: str, accession: str, primary_document: str, accepted_at: datetime
    ) -> CoverPageParse:
        # The root copy, never an `xsl.../` rendering of it (plan T11d).
        root_document = re.sub(r"^xsl[^/]*/", "", primary_document)
        path = edgar_raw.download_filing_file(
            cik, accession, root_document, settings=self._settings, client=self._client
        )
        try:
            document = path.read_bytes()
            parsed = parse_cover_page(
                document,
                accession=accession,
                accepted_at=accepted_at,
                exchange_axis=self._settings.edgar.exchange_axis_listings,
                split_contexts=self._settings.edgar.cover_split_contexts,
            )
        finally:
            path.unlink(missing_ok=True)  # the document is deleted after parsing
        self._save_cover_cache(accession, cik, parsed)
        self.cover_incomplete_listings += parsed.incomplete_listings
        self.cover_exchange_axis_mismatch += parsed.exchange_axis_mismatch
        return parsed

    def _cover_cache_path(self, accession: str) -> Path:
        # One entry per accession: `parse_cover_page` does not depend on the
        # CIK asking. The entry records the entity it names, and only that CIK
        # is served its listings (co-registrants of a combined filing are not).
        edgar_raw.validate_accession(accession)
        return self._cache / "cover" / f"v{COVER_VERSION}" / f"{accession}.json"

    def _load_cover_cache(self, accession: str) -> _CachedCoverPage | None:
        try:
            data = json.loads(self._cover_cache_path(accession).read_bytes())
            if data.get("version") != COVER_VERSION or data.get("accession") != accession:
                return None
            return _CachedCoverPage(
                entity_cik=str(data["entity_cik"]),
                listings=tuple(CoverListing(*item) for item in data["listings"]),
                facts=tuple(_fact_from_json(f) for f in data["facts"]),
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None  # absent, truncated or another version: fetch again

    def _save_cover_cache(self, accession: str, cik: str, parsed: CoverPageParse) -> None:
        data = {
            "version": COVER_VERSION,
            "accession": accession,
            "cik": cik,
            "entity_cik": parsed.cover.cik,
            "listings": [
                [item.title, item.ticker, item.exchange] for item in parsed.cover.listings
            ],
            "facts": [_fact_to_json(f) for f in parsed.facts],
            # #612: the listings the parse skipped, so they are diagnosable
            # from disk as an FSN manifest's are. Not read back: an entry
            # written before #612 lacks it and still loads (no version bump).
            "incomplete_listings": parsed.incomplete_listings,
        }
        edgar_raw.write_atomic(self._cover_cache_path(accession), json.dumps(data).encode("utf-8"))

    def filing_headers(self, cik: str, forms: Sequence[str]) -> list[FilingHeader]:
        """SIC headers of `cik`'s filings whose base form is in `forms`: from
        FSN with no request, plus a ranged SGML header where the module
        docstring's "Cover pages and headers" section says one is owed."""
        self._ensure_fsn()
        stamps = self._read_stamps(cik)
        fsn_cache = self._load_fsn_cache(cik)
        wanted = set(forms)
        lag_start = self._lag_window_start()
        header_start = datetime(
            self._settings.edgar.header_start_year, 1, 1, tzinfo=_EASTERN
        ).astimezone(UTC)

        headers: list[FilingHeader] = []
        for accession, record in stamps.items():
            if record.accepted_at is None:
                continue
            base_form = record.form.removesuffix("/A")
            if base_form not in wanted:
                continue
            cached = self._load_header_cache(cik, accession)
            if cached is not None:
                self._note_cache_hit(accession)  # #610 policy 1, #3259
                headers.append(
                    FilingHeader(cik, accession, record.form, cached.sic, record.accepted_at)
                )
                continue
            fsn_filing = fsn_cache.get(accession)
            if fsn_filing is not None and fsn_filing.sic is not None:
                self._succeeded_this_run.add(accession)  # #3259
                headers.append(
                    FilingHeader(cik, accession, record.form, fsn_filing.sic, record.accepted_at)
                )
                continue
            if fsn_filing is not None:
                # a blank FSN SIC (#174: FSN's blanks are 8-Ks): a lag-window
                # ranged header still brings a de-SPAC's new SIC.
                if record.accepted_at >= lag_start:
                    header = self._maybe_ranged_header(
                        cik, accession, record.form, base_form, record.accepted_at
                    )
                    if header is not None:
                        headers.append(header)
                continue
            # absent from FSN entirely
            if base_form in _REGISTRATION_FORMS:
                if record.accepted_at >= header_start:
                    header = self._maybe_ranged_header(
                        cik, accession, record.form, base_form, record.accepted_at
                    )
                    if header is not None:
                        headers.append(header)
            elif record.accepted_at >= lag_start:
                header = self._maybe_ranged_header(
                    cik, accession, record.form, base_form, record.accepted_at
                )
                if header is not None:
                    headers.append(header)
        headers.sort(key=lambda h: (h.accepted_at, h.accession))
        return headers

    def _maybe_ranged_header(
        self, cik: str, accession: str, form: str, base_form: str, accepted_at: datetime
    ) -> FilingHeader | None:
        """`_ranged_header`, gated by the quarantine check and wrapped in
        `_guarded` (T11h): a mismatched accession, or a 404/410, is skipped."""
        if self._is_quarantined(accession):
            self._quarantined_this_run.add(accession)
            self.quarantined += 1
            return None
        return self._guarded(
            accession, base_form, lambda: self._ranged_header(cik, accession, form, accepted_at)
        )

    def _ranged_header(
        self, cik: str, accession: str, form: str, accepted_at: datetime
    ) -> FilingHeader:
        cached = self._load_header_cache(cik, accession)
        if cached is None:
            text = edgar_raw.filing_sgml_header(
                cik, accession, settings=self._settings, client=self._client
            )
            parsed = parse_sgml_header(text, cik=cik)
            if parsed.accession != accession:
                raise ValueError(
                    f"SGML header requested for {accession} names accession {parsed.accession!r}"
                )
            self._save_header_cache(accession, cik, parsed.sic)
            sic = parsed.sic
        else:
            sic = cached.sic
        return FilingHeader(cik, accession, form, sic, accepted_at)

    def _header_cache_path(self, cik: str, accession: str) -> Path:
        # Keyed per CIK: a combined filing's header gives each co-registrant
        # its own FILER block's SIC (#249 safety review).
        edgar_raw.validate_accession(accession)
        return self._cache / "header" / f"v{HEADER_VERSION}" / f"{int(cik)}" / f"{accession}.json"

    def _load_header_cache(self, cik: str, accession: str) -> _CachedHeader | None:
        try:
            data = json.loads(self._header_cache_path(cik, accession).read_bytes())
            if (
                data.get("version") != HEADER_VERSION
                or data.get("accession") != accession
                or data.get("cik") != cik
            ):
                return None
            return _CachedHeader(sic=data["sic"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None  # absent, truncated or another version: fetch again

    def _save_header_cache(self, accession: str, cik: str, sic: int | None) -> None:
        data = {"version": HEADER_VERSION, "accession": accession, "cik": cik, "sic": sic}
        edgar_raw.write_atomic(
            self._header_cache_path(cik, accession), json.dumps(data).encode("utf-8")
        )

    def delistings(
        self,
        since: datetime | None = None,
        *,
        accessions: Collection[str] | None = None,
        indexed_after: datetime | None = None,
    ) -> list[DelistingFiling]:
        """Forms 25, 25/A, 25-NSE and 25-NSE/A, de-duplicated by
        accession as `filing_index` de-duplicates its own rows (the
        exchange's own copy of a 25-NSE dropped). With a bound stored index,
        `since` limits the index read before documents or stamps are scanned.
        An issuer's own Form 25
        or 25/A filed as HTML, under one CIK, is read by
        `parse_delisting_html` (#3084; most issuer notices since 2019 are
        HTML, not XML); one naming no class or exchange is counted on
        `.unread_html_delistings` and not fetched again. Any other
        `primaryDocument` that is not an `.xml` file is not downloaded:
        counted on `.pre_xml_delistings` (`parse_delisting` reads XML only,
        and the index runs from 1993, long before EDGAR's XML forms). A
        cached parse, or a quarantined accession (T11h), makes no request.
        A filing accepted before `edgar.delisting_documents_since` (#3814)
        keeps its index row but is neither fetched nor returned: counted on
        `.pre_floor_delistings`."""
        if (
            since is None
            and accessions is None
            and indexed_after is None
            and self._delisting_cursor is not None
        ):
            previous = self._stored_delisting_filings()
            fresh = self.delistings(indexed_after=self._delisting_cursor)
            unresolved = self._unresolved_delisting_accessions()
            if unresolved:
                fresh.extend(self.delistings(accessions=unresolved))
            keys = {
                (row.cik, row.form, row.class_title, row.exchange, row.accepted_at): row
                for row in previous
            }
            keys.update(
                {
                    (row.cik, row.form, row.class_title, row.exchange, row.accepted_at): row
                    for row in fresh
                }
            )
            return sorted(keys.values(), key=lambda row: (row.accepted_at, row.accession))
        if since is not None:
            since = ensure_tz_aware_utc(since, field_name="since")
        self._maybe_use_stored_index()
        self.pre_xml_delistings = 0
        self.pre_floor_delistings = 0
        self.unstamped_delistings = 0
        self.unread_html_delistings = 0
        delisting_floor = datetime.combine(
            self._settings.edgar.delisting_documents_since, time.min, tzinfo=_EASTERN
        )
        start = (self._settings.edgar.index_first_year, 1)
        last = quarter_of(self._now())
        quarters = [(y, q) for y in range(start[0], last[0] + 1) for q in range(1, 5)]
        quarters = [q for q in quarters if start <= q <= last]

        kept: dict[str, dict[str, tuple[UnstampedFiling, Quarter]]] = {}
        preferred_cik: dict[str, str] = {}
        if self._index_conn is not None:
            stored = self._stored_form_rows(
                _DELISTING_FORMS,
                first=True,
                accepted_after=since - timedelta(microseconds=1) if since is not None else None,
                indexed_after=indexed_after,
                accessions=accessions,
            )
            # An unstamped pending row has no acceptance to compare to the
            # cursor. It will be picked up once stamped into filing_index.
            pending = self._pending_rows(_DELISTING_FORMS) if since is None else []
            if accessions is not None:
                pending = [row for row in pending if row.accession in accessions]
            pending_keys = {(row.cik, row.accession) for row in pending}
            selected = issuer_delistings(
                [
                    UnstampedFiling(
                        row.cik, row.company_name, row.form, row.accession, row.filed_on
                    )
                    for row in stored
                ]
                + pending
            )
            preferred_cik = {
                accession: row.cik for accession, row in first_per_accession(selected).items()
            }
            if self._index_touched_only and self._index_touched_ciks is not None:
                selected = self._batch_delisting_rows(selected, self._index_touched_ciks)
            pending_kept: dict[str, dict[str, tuple[UnstampedFiling, Quarter]]] = {}
            for filing in selected:
                # Settle by the first-known filed_on's quarter, pending or not.
                quarter = (filing.filed_on.year, (filing.filed_on.month - 1) // 3 + 1)
                kept.setdefault(filing.cik, {}).setdefault(filing.accession, (filing, quarter))
                if (filing.cik, filing.accession) in pending_keys:
                    pending_kept.setdefault(filing.cik, {})[filing.accession] = (filing, quarter)
            stamps = {
                cik: {a: loaded[a] for a in kept[cik] if a in loaded}
                for cik in kept
                for loaded in (self._read_stamps(cik),)
            }
            for cik, loaded in self._stamp_each(pending_kept):
                stamps[cik].update({a: loaded[a] for a in pending_kept[cik] if a in loaded})
        else:
            delisting_ciks: dict[str, set[str]] = {}
            for _, quarterly_row in self._rows(quarters, last):
                if quarterly_row.form in _DELISTING_FORMS:
                    delisting_ciks.setdefault(quarterly_row.accession, set()).add(quarterly_row.cik)
            for quarter, quarterly_row in self._rows(quarters, last):
                if quarterly_row.form not in _DELISTING_FORMS:
                    continue
                if (
                    quarterly_row.form in _EXCHANGE_FORMS
                    and _filed_by(quarterly_row)
                    and len(delisting_ciks[quarterly_row.accession]) > 1
                ):
                    continue  # the exchange's copy of a 25-NSE
                kept.setdefault(quarterly_row.cik, {}).setdefault(
                    quarterly_row.accession, (quarterly_row, quarter)
                )
            # #2616: of each CIK's full-history stamps, only its delisting rows'.
            stamps = {
                cik: {a: loaded[a] for a in kept[cik] if a in loaded}
                for cik, loaded in self._stamp_each(kept)
            }
        # One result per accession (plan T11f): a Form 25 kept under several
        # CIKs is served once, from the first CIK (index order) that stamps it.
        candidates: dict[str, list[tuple[str, SubmissionRecord | None]]] = {}
        for cik, rows in kept.items():
            for accession in rows:
                candidates.setdefault(accession, []).append((cik, stamps[cik].get(accession)))
        results: list[DelistingFiling] = []
        for accession, options in candidates.items():
            stamped = [
                (c, r, r.accepted_at)
                for c, r in options
                if r is not None and r.accepted_at is not None
            ]
            if accession in preferred_cik:
                stamped.sort(key=lambda candidate: candidate[0] != preferred_cik[accession])
            if not stamped:
                # Every unstamped delisting accession, so an exchange-only 25-NSE
                # (a row `filing_index` never keeps) is visible too. It overlaps
                # `.unstamped_filings` for subject-company rows: never add the two.
                self.unstamped_delistings += 1
                continue
            cik, record, accepted_at = stamped[0]
            if accepted_at < delisting_floor:
                self.pre_floor_delistings += 1  # #3814: index row kept, document not read
                self._pre_floor_accessions.add(accession)
                continue
            if accessions is not None and accession not in accessions:
                continue
            cached = self._load_delisting_cache(accession)
            if cached is not None:
                self._note_cache_hit(accession)  # #610 policy 1, #3259
                results.append(
                    DelistingFiling(
                        cik=cached.cik,
                        form=cached.form,
                        class_title=cached.class_title,
                        exchange=cached.exchange,
                        accession=accession,
                        accepted_at=accepted_at,
                        effective_on=cached.effective_on,
                    )
                )
                continue
            html_form = _is_html_document(record.primary_document) and (
                record.form in HTML_DELISTING_FORMS and len(options) == 1
            )
            if not record.primary_document.lower().endswith(".xml") and not html_form:
                self.pre_xml_delistings += 1
                continue
            if html_form and self._unread_html_delisting(accession):
                self.unread_html_delistings += 1  # #3084: read before, no class or exchange
                continue
            if self._is_quarantined(accession):
                self._quarantined_this_run.add(accession)
                self.quarantined += 1
                continue
            delisting_fetch: Callable[[], DelistingFiling | None] = partial(
                self._fetch_html_delisting if html_form else self._fetch_delisting,
                cik,
                accession,
                record.form,
                record.primary_document,
                accepted_at,
            )
            parsed = self._guarded(accession, record.form.removesuffix("/A"), delisting_fetch)
            if parsed is not None:
                results.append(parsed)
        if since is not None:
            results = [d for d in results if d.accepted_at >= since]
        results.sort(key=lambda d: (d.accepted_at, d.accession))
        return results

    def _fetch_delisting(
        self, cik: str, accession: str, form: str, primary_document: str, accepted_at: datetime
    ) -> DelistingFiling:
        # The root copy, never an `xsl.../` rendering of it (as `_fetch_cover_page`, T11d).
        root_document = re.sub(r"^xsl[^/]*/", "", primary_document)
        path = edgar_raw.download_filing_file(
            cik, accession, root_document, settings=self._settings, client=self._client
        )
        try:
            text = path.read_text(encoding="utf-8")
            parsed = parse_delisting(text, form=form, accession=accession, accepted_at=accepted_at)
        finally:
            path.unlink(missing_ok=True)  # the document is deleted after parsing
        self._save_delisting_cache(accession, parsed)
        return parsed

    def transfer_registrations(
        self, filings: Sequence[DelistingFiling]
    ) -> list[ExchangeTransferRegistration]:
        """Nearby 8-A documents that name a Form 25 class on a new exchange.

        The index supplies the pair and acceptance times; the document supplies
        class and destination. Only selected fresh Form 25s are asked, so this
        never walks every 8-A in the index during nightly ingest.
        """
        if self._index_conn is None:
            return []
        result: list[ExchangeTransferRegistration] = []
        by_cik: dict[str, list[stored_index.FilingRow | stored_index.Listing]] = {}
        for filing in filings:
            if filing.accession.startswith("stored:"):
                continue
            if filing.cik not in by_cik:
                by_cik[filing.cik] = self._index_for_cik(filing.cik, first=True)
            rows = by_cik[filing.cik]
            filed_day = filing.accepted_at.astimezone(_EASTERN).date()
            for row in rows:
                if row.form not in {"8-A12B", "8-A12G"}:
                    continue
                registered_day = row.accepted_at.astimezone(_EASTERN).date()
                low, high = sorted((filed_day, registered_day))
                sessions = 0
                while low < high and sessions <= self._settings.master.transfer_window_sessions:
                    low = next_session(low)
                    sessions += 1
                if low != high or sessions > self._settings.master.transfer_window_sessions:
                    continue
                record = self._read_stamps(row.cik).get(row.accession)
                if record is None or not _is_html_document(record.primary_document):
                    continue
                class_key = hashlib.sha256(
                    f"{filing.class_title}\0{filing.exchange}".encode()
                ).hexdigest()[:16]
                cache_path = (
                    self._cache
                    / "transfer_8a"
                    / f"v{TRANSFER_8A_VERSION}"
                    / row.accession
                    / f"{filing.accession}-{class_key}.json"
                )
                parsed = None
                cached = False
                try:
                    data = json.loads(cache_path.read_text(encoding="utf-8"))
                    if (
                        data.get("version") == TRANSFER_8A_VERSION
                        and data.get("old_class") == filing.class_title
                        and data.get("old_exchange") == filing.exchange
                    ):
                        cached = True
                        if data.get("exchange") and data.get("valid_from"):
                            parsed = (data["exchange"], date.fromisoformat(data["valid_from"]))
                except (OSError, ValueError, TypeError):
                    pass
                if not cached:
                    path = edgar_raw.download_filing_file(
                        row.cik,
                        row.accession,
                        record.primary_document,
                        settings=self._settings,
                        client=self._client,
                        max_bytes=self._settings.edgar.form25_html_max_bytes,
                    )
                    try:
                        html_text = path.read_bytes().decode("utf-8", errors="replace")
                    finally:
                        path.unlink(missing_ok=True)
                    parsed = parse_8a_exchange_transfer(
                        html_text,
                        old_class=filing.class_title,
                        old_exchange=filing.exchange,
                        accepted_day=registered_day,
                    )
                    edgar_raw.write_atomic(
                        cache_path,
                        json.dumps(
                            {
                                "version": TRANSFER_8A_VERSION,
                                "old_class": filing.class_title,
                                "old_exchange": filing.exchange,
                                "exchange": parsed[0] if parsed else None,
                                "valid_from": parsed[1].isoformat() if parsed else None,
                            }
                        ).encode("utf-8"),
                    )
                if parsed is not None:
                    exchange, valid_from = parsed
                    result.append(
                        ExchangeTransferRegistration(
                            filing.cik,
                            filing.accession,
                            row.accession,
                            row.accepted_at,
                            exchange,
                            valid_from,
                            filing.class_title,
                            filing.exchange,
                        )
                    )
        return result

    def _fetch_html_delisting(
        self, cik: str, accession: str, form: str, primary_document: str, accepted_at: datetime
    ) -> DelistingFiling | None:
        """An issuer's HTML Form 25 (#3084), read by `parse_delisting_html`
        under the one CIK the index lists it for. A document whose layout
        names no class or no single exchange is not a malformed filing (a
        third of the sampled issuers leave the exchange line blank): it is
        recorded nowhere as a failure, which would trip the run's failure
        share, but kept in `delisting_html_unread/` and counted on
        `.unread_html_delistings`, so it is never fetched again under this
        `DELISTING_HTML_VERSION`. A 404 or 410 still goes to the failure policy."""
        try:
            path = edgar_raw.download_filing_file(
                cik,
                accession,
                primary_document,
                settings=self._settings,
                client=self._client,
                max_bytes=self._settings.edgar.form25_html_max_bytes,
            )
        except edgar_raw.FilingTooLargeError as why:
            # A pre-existing raw cache can be over the cap too.
            edgar_raw.cached_filing_path(
                cik, accession, primary_document, settings=self._settings
            ).unlink(missing_ok=True)
            self._save_unread_html_delisting(accession, str(why), over_cap=True)
            return None
        try:
            text = path.read_bytes().decode("utf-8", errors="replace")
        finally:
            path.unlink(missing_ok=True)  # the document is deleted after parsing
        try:
            parsed = parse_delisting_html(
                text, cik=cik, form=form, accession=accession, accepted_at=accepted_at
            )
        except ValueError as why:
            self._save_unread_html_delisting(accession, str(why))
            return None
        self._save_delisting_cache(accession, parsed)
        return parsed

    def _save_unread_html_delisting(
        self, accession: str, reason: str, *, over_cap: bool = False
    ) -> None:
        """Remember an unreadable issuer Form 25 without failing the run."""
        data = {"version": DELISTING_HTML_VERSION, "accession": accession, "reason": reason}
        if over_cap:
            data["max_bytes"] = self._settings.edgar.form25_html_max_bytes
        edgar_raw.write_atomic(self._unread_html_path(accession), json.dumps(data).encode("utf-8"))
        self.unread_html_delistings += 1

    def _unread_html_path(self, accession: str) -> Path:
        edgar_raw.validate_accession(accession)
        return (
            self._cache
            / "delisting_html_unread"
            / f"v{DELISTING_HTML_VERSION}"
            / f"{accession}.json"
        )

    def _unread_html_delisting(self, accession: str) -> bool:
        """Whether `accession`'s HTML Form 25 was read under this
        `DELISTING_HTML_VERSION` and named no class or exchange."""
        path = self._unread_html_path(accession)  # validates first, outside the try
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError):
            return False
        return (
            isinstance(data, dict)
            and data.get("version") == DELISTING_HTML_VERSION
            and data.get("accession") == accession
            and (
                "max_bytes" not in data
                or data["max_bytes"] == self._settings.edgar.form25_html_max_bytes
            )
        )

    def form25_evidence(
        self,
        cik: str,
        accession: str,
        form: str,
        primary_document: str,
        accepted_at: datetime,
    ) -> Form25Evidence | None:
        """The reason evidence (Rule 12d2-2 provision) of one Form 25 or 25-NSE
        (plan T327, #2670), known at `accepted_at`, or `None` when the document is
        unreadable or missing (skipped and recorded as every per-document fetch
        is). A cached parse makes no request. The notice exhibit's text is not
        fetched here: `notice_text` stays `None` until a caller reads one."""
        cached = self._load_form25_evidence_cache(accession, accepted_at)
        if cached is not None:
            self._note_cache_hit(accession)
            return cached
        if self._is_quarantined(accession):
            self._quarantined_this_run.add(accession)
            self.quarantined += 1
            return None
        return self._guarded(
            accession,
            form.removesuffix("/A"),
            partial(
                self._fetch_form25_evidence, cik, accession, form, primary_document, accepted_at
            ),
        )

    def _fetch_form25_evidence(
        self, cik: str, accession: str, form: str, primary_document: str, accepted_at: datetime
    ) -> Form25Evidence:
        root_document = re.sub(r"^xsl[^/]*/", "", primary_document)
        path = edgar_raw.download_filing_file(
            cik, accession, root_document, settings=self._settings, client=self._client
        )
        try:
            text = path.read_text(encoding="utf-8")
            parsed = parse_form25_evidence(
                text, form=form, accession=accession, accepted_at=accepted_at
            )
        finally:
            path.unlink(missing_ok=True)
        data = {
            "version": FORM25_EVIDENCE_VERSION,
            "accession": accession,
            "cik": parsed.cik,
            "form": parsed.form,
            "class_title": parsed.class_title,
            "exchange": parsed.exchange,
            "provision": parsed.provision,
        }
        edgar_raw.write_atomic(
            self._form25_evidence_cache_path(accession), json.dumps(data).encode("utf-8")
        )
        return parsed

    def _form25_evidence_cache_path(self, accession: str) -> Path:
        edgar_raw.validate_accession(accession)
        return (
            self._cache / "delisting_evidence" / f"v{FORM25_EVIDENCE_VERSION}" / f"{accession}.json"
        )

    def _load_form25_evidence_cache(
        self, accession: str, accepted_at: datetime
    ) -> Form25Evidence | None:
        path = self._form25_evidence_cache_path(accession)  # validates first, outside the try
        try:
            data = json.loads(path.read_bytes())
            if data.get("version") != FORM25_EVIDENCE_VERSION or data.get("accession") != accession:
                return None
            provision = data.get("provision")
            return Form25Evidence(
                cik=str(data["cik"]),
                form=str(data["form"]),
                class_title=str(data["class_title"]),
                exchange=str(data["exchange"]),
                accession=accession,
                accepted_at=accepted_at,  # the stamp is re-applied, as for `_CachedDelisting`
                provision=str(provision) if provision else None,
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def _batch_delisting_rows(
        self, selected: Sequence[UnstampedFiling], touched: frozenset[str]
    ) -> list[UnstampedFiling]:
        """The delisting rows a `touched_only` binding stamps (#4085): every row of
        each accession whose result could name a touched CIK, or whose handling
        moves the failure check. The caller keeps a result only when its `cik`
        is touched, and that `cik` is the cached parse's, else the document's
        issuer. An accession is kept when:

        - a touched CIK lists it (every lister is kept, so the preferred-CIK
          order and the one-CIK HTML rule see the same candidates);
        - its delisting cache names a touched CIK;
        - it is an exchange form listed only by its filer (an exchange-only
          25-NSE, which `issuer_delistings` keeps): its issuer is known only from
          the document;
        - the failure store holds it, so its pre-floor and re-parse bookkeeping
          (`_check_cross_day_pairs`) is what an unrestricted pass records.

        Any other accession is uncached or cached under an untouched CIK, and is
        listed by untouched issuers only: its result names no touched CIK."""
        failing = self._failure_store().keys()
        listers: dict[str, set[str]] = defaultdict(set)
        forms: dict[str, set[str]] = defaultdict(set)
        for filing in selected:
            listers[filing.accession].add(filing.cik)
            forms[filing.accession].add(filing.form)
        keep: set[str] = set()
        for accession, ciks in listers.items():
            exchange_only = forms[accession] <= _EXCHANGE_FORMS and all(
                int(cik) == int(accession[:10]) for cik in ciks
            )
            if ciks & touched or accession in failing or exchange_only:
                keep.add(accession)
                continue
            cached = self._load_delisting_cache(accession)
            if cached is not None and cached.cik in touched:
                keep.add(accession)
        return [filing for filing in selected if filing.accession in keep]

    def _delisting_cache_path(self, accession: str) -> Path:
        edgar_raw.validate_accession(accession)
        return self._cache / "delisting" / f"v{DELISTING_VERSION}" / f"{accession}.json"

    def _load_delisting_cache(self, accession: str) -> _CachedDelisting | None:
        path = self._delisting_cache_path(accession)  # validates first, outside the try
        try:
            data = json.loads(path.read_bytes())
            if data.get("version") != DELISTING_VERSION or data.get("accession") != accession:
                return None
            effective = data.get("effective_on")
            return _CachedDelisting(
                cik=str(data["cik"]),
                form=str(data["form"]),
                class_title=str(data["class_title"]),
                exchange=str(data["exchange"]),
                effective_on=date.fromisoformat(effective) if effective else None,
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None  # absent, truncated or another version: fetch again

    def _save_delisting_cache(self, accession: str, parsed: DelistingFiling) -> None:
        data = {
            "version": DELISTING_VERSION,
            "accession": accession,
            "cik": parsed.cik,
            "form": parsed.form,
            "class_title": parsed.class_title,
            "exchange": parsed.exchange,
            "effective_on": parsed.effective_on.isoformat() if parsed.effective_on else None,
        }
        edgar_raw.write_atomic(
            self._delisting_cache_path(accession), json.dumps(data).encode("utf-8")
        )

    # --- filing-name listings (T184b, #1597) -----------------------------------

    def filename_listings(self, cik: str) -> list[FilenameListing]:
        """`cik`'s filing-name readings (spec amendment 2026-10-12, #1597),
        sorted by `accepted_at`, then accession, then ticker. A CIK whose answer
        is partial (a fetch failed or is quarantined, a Form 25 is not in the
        delisting cache) is listed on `.filename_incomplete_ciks`; its
        Form 25 `valid_from` is the acceptance session, which T184e replaces by
        the security's first session (#974). `[]`, with no
        request and no cache file, while `edgar.filename_listings` is off.

        From the stamps (the submissions record, never refetched here): one
        reading per `edgar.filename_listing_forms` filing accepted on or
        after `edgar.filename_listings_since` and before the CIK's first
        cover-page filing; that first cover-page filing's own prefix (one
        more `index.json`, its form as stamped, no exchange); and one
        reading per cached Form 25 of the CIK whose exhibit file name
        carries a ticker. A 10-K costs one `index.json` and, when the index
        names an instance, one primary-document read capped at
        `edgar.filename_document_max_bytes`; only the extract is cached
        (`filename/v1/<cik>.json`, by accession) and an accession cached
        costs no request. A fetch that fails (404, a malformed index) is the
        existing failure policy's (`_guarded`): counted, no cache entry,
        asked again next run, never a guessed ticker.

        `dei_symbol` is the same filing's FSN tag (a symbol-only tag or a
        listing's ticker; the one equal to the prefix when several), `None`
        when it has none or when its FSN entry predates #1624 (counted on
        `.filename_fsn_no_symbol_only`)."""
        if not self._settings.edgar.filename_listings:
            return []
        _validate_cik(cik)
        self._ensure_fsn()
        edgar_settings = self._settings.edgar
        stamps = self._read_stamps(cik)
        cache = self._load_filename_cache(cik)
        first_cover = self._first_cover_filing(cik, stamps)
        first_cover_at = first_cover.accepted_at if first_cover is not None else None
        since = datetime.combine(edgar_settings.filename_listings_since, time.min, tzinfo=_EASTERN)
        forms = set(edgar_settings.filename_listing_forms)
        fsn_cache = self._load_fsn_cache(cik)
        fsn_tags = self._fsn_recorded_symbol_only(cik)
        counts = _FilenameCounts()
        # #2932: the three passes' fetches, in the passes' order. The pool only
        # prefetches them; each pass below still takes its extract, counts,
        # caches and fails in this order, so the answer is the sequential one.
        in_window = [
            record
            for record in stamps.values()
            if record.accepted_at is not None
            and record.form in forms
            and record.accepted_at >= since
            and (first_cover_at is None or record.accepted_at < first_cover_at)
        ]
        form25s = [
            record
            for record in stamps.values()
            if record.accepted_at is not None
            and record.form in _DELISTING_FORMS
            and record.accepted_at >= since
        ]
        jobs = [(record, True) for record in in_window]
        if first_cover is not None and first_cover.accepted_at is not None:
            jobs.append((first_cover, False))
        jobs.extend((record, False) for record in form25s if self._own_form25(cik, record))
        asks = any(
            _filename_cache_hit(cache, record, read_document) is None
            and not self._is_quarantined(record.accession)
            for record, read_document in jobs
        )
        if asks:
            self._filename_ciks_asked.add(cik)  # #2932: the share's denominator
        pool: ThreadPoolExecutor | None = None
        prefetched: dict[tuple[str, bool], Future[_FilenameExtract]] = {}
        listings: list[FilenameListing] = []
        try:
            pool, prefetched = self._prefetch_filename_extracts(cik, cache, jobs)
            for record in in_window:
                assert record.accepted_at is not None  # in_window holds stamped filings only
                extract = self._filename_extract(
                    cik, cache, record, read_document=True, prefetched=prefetched
                )
                if extract is None:
                    continue
                counts.read += 1
                if extract.name is None:
                    counts.no_instance += 1
                    continue
                title, exchange = _common_line(extract.pairs)
                if exchange is None:
                    counts.no_exchange += 1
                fsn_filing = fsn_cache.get(record.accession)
                coregistrant = self._coregistrant_copy(cik, record.accession, fsn_cache)
                if fsn_filing is None and not coregistrant:
                    counts.fsn_missing += 1
                elif fsn_filing is not None and fsn_tags.get(record.accession) is None:
                    counts.fsn_no_symbol_only += 1
                listings.append(
                    FilenameListing(
                        cik=cik,
                        accession=record.accession,
                        form=record.form,
                        accepted_at=record.accepted_at,
                        valid_from=_session_of(record.accepted_at),
                        ticker=extract.name,
                        exchange=exchange,
                        class_title=title,
                        dei_symbol=_dei_symbol(
                            extract.name, fsn_filing, fsn_tags.get(record.accession)
                        ),
                        coregistrant=coregistrant,
                    )
                )

            if first_cover is not None and first_cover.accepted_at is not None:
                extract = self._filename_extract(
                    cik, cache, first_cover, read_document=False, prefetched=prefetched
                )
                if extract is not None and extract.name is not None:
                    listings.append(
                        FilenameListing(
                            cik=cik,
                            accession=first_cover.accession,
                            form=first_cover.form,
                            accepted_at=first_cover.accepted_at,
                            valid_from=_session_of(first_cover.accepted_at),
                            ticker=extract.name,
                            exchange=None,
                            class_title=None,
                            dei_symbol=None,
                        )
                    )

            for record in form25s:
                assert record.accepted_at is not None  # form25s holds stamped filings only
                cached = self._load_delisting_cache(record.accession)
                if cached is None:
                    counts.form25_uncached += 1
                    self.filename_incomplete_ciks.add(cik)
                    continue
                if cached.cik != cik:
                    continue  # the exchange's copy of a 25-NSE: the subject company keeps it
                extract = self._filename_extract(
                    cik, cache, record, read_document=False, prefetched=prefetched
                )
                if extract is None:
                    continue
                if extract.name is None:
                    counts.form25_no_exhibit += 1
                    continue
                counts.form25_read += 1
                listings.append(
                    FilenameListing(
                        cik=cik,
                        accession=record.accession,
                        form=cached.form,
                        accepted_at=record.accepted_at,
                        valid_from=_session_of(record.accepted_at),
                        ticker=extract.name,
                        exchange=cached.exchange,
                        class_title=cached.class_title,
                        dei_symbol=None,
                    )
                )
        except (httpx.HTTPStatusError, httpx.TransportError) as error:
            if _item_failure(error) is None:
                raise  # a 403/429 block given up on, or another refusal: as before
            # #2932: a 5xx or a transport error past the retries fails this CIK
            # closed (no answer, the failed filing uncached, asked again next
            # run); `check_failures` fails the run past the share threshold.
            self.filename_incomplete_ciks.add(cik)
            message = self._stored_message(f"{type(error).__name__}: {error}")
            self.filename_fetch_failed_ciks.setdefault(cik, message)
            self._filename_failed_streak += 1
            limit = edgar_settings.filename_fetch_outage_ciks
            if self._filename_failed_streak >= limit:
                raise FilenameFetchOutageError(
                    f"filename fetch stopped: {limit} CIKs in a row failed past the retries "
                    f"(edgar.filename_fetch_outage_ciks), an SEC outage; nothing failed is "
                    f"cached, rerun once SEC answers; last: {cik} {message}"
                ) from error
            return []
        finally:
            if pool is not None:
                # A queued job is dropped unrun; its future is never asked again.
                pool.shutdown(wait=True, cancel_futures=True)

        if asks:
            self._filename_failed_streak = 0  # #2934: SEC answered this CIK
        if cik not in self._filename_counted:
            self._filename_counted.add(cik)
            self.filename_10ks_read += counts.read
            self.filename_no_instance += counts.no_instance
            self.filename_no_exchange += counts.no_exchange
            self.filename_form25_read += counts.form25_read
            self.filename_form25_no_exhibit += counts.form25_no_exhibit
            self.filename_form25_uncached += counts.form25_uncached
            self.filename_fsn_no_symbol_only += counts.fsn_no_symbol_only
            self.filename_fsn_missing += counts.fsn_missing
        listings.sort(key=lambda e: (e.accepted_at, e.accession, e.ticker))
        return listings

    def _coregistrant_copy(
        self, cik: str, accession: str, fsn_cache: Mapping[str, FsnFiling]
    ) -> bool:
        """Whether `accession` is a combined filing another CIK filed (#2941):
        FSN keys it to another CIK and not to `cik`, or its per-document
        cover cache names another entity, the two tests `_company_facts`
        applies to a co-registrant's copy. Both read the filing's own
        entity, known at its acceptance."""
        if accession in self._fsn_extracted_accessions and accession not in fsn_cache:
            return True
        cover = self._load_cover_cache(accession)
        return cover is not None and cover.entity_cik != cik

    def _own_form25(self, cik: str, record: SubmissionRecord) -> bool:
        """Whether `filename_listings`' Form 25 pass will ask for `record`: a
        delisting-cache entry naming `cik` (the pass's own test). A cache path
        that refuses the accession plans nothing; the pass raises as before."""
        try:
            cached = self._load_delisting_cache(record.accession)
        except ValueError:
            return False
        return cached is not None and cached.cik == cik

    def _prefetch_filename_extracts(
        self,
        cik: str,
        cache: Mapping[str, _FilenameExtract],
        jobs: Sequence[tuple[SubmissionRecord, bool]],
    ) -> tuple[ThreadPoolExecutor | None, dict[tuple[str, bool], Future[_FilenameExtract]]]:
        """Start `jobs`' fetches (#2932) on at most `edgar.filename_fetch_workers`
        threads: only the ones `_filename_extract` would fetch (no cache hit,
        not quarantined), each once. Every request still waits on
        `edgar_raw`'s one process-wide limiter, with its retry policy and
        `User-Agent`. Nothing here counts, caches or records a failure: the
        caller's passes take each future in order through `_filename_extract`.
        A pool of 1, or fewer than two fetches, starts no thread."""
        workers = self._settings.edgar.filename_fetch_workers
        if workers <= 1:
            return None, {}
        todo: dict[tuple[str, bool], tuple[SubmissionRecord, bool]] = {}
        for record, read_document in jobs:
            key = (record.accession, read_document)
            if key in todo or _filename_cache_hit(cache, record, read_document) is not None:
                continue
            if self._is_quarantined(record.accession):
                continue
            todo[key] = (record, read_document)
        if len(todo) < 2:
            return None, {}
        pool = ThreadPoolExecutor(
            max_workers=min(workers, len(todo)), thread_name_prefix="edgar-filename"
        )
        # One future per job, set by its worker, and the caller's context per
        # job (the retry observer is a ContextVar). `map` queues every job now;
        # the boundary test refuses any `.submit` outside the broker wrapper.
        # Each job carries its own future, context and record (#3039): the
        # caller takes futures out of its copy of the dict in order, often
        # before a worker has picked the job up, so a job must never look its
        # future up there (a miss died unseen in the pool and the caller
        # waited on that future forever).
        futures: dict[tuple[str, bool], Future[_FilenameExtract]] = {key: Future() for key in todo}
        work = [
            (futures[key], contextvars.copy_context(), record, read_document)
            for key, (record, read_document) in todo.items()
        ]

        def run(
            job: tuple[Future[_FilenameExtract], contextvars.Context, SubmissionRecord, bool],
        ) -> None:
            future, context, record, read_document = job
            if not future.set_running_or_notify_cancel():
                return
            try:
                extract = context.run(
                    self._fetch_filename_extract, cik, record, read_document, on_worker=True
                )
            except BaseException as error:  # handed to the caller, raised in order there
                future.set_exception(error)
            else:
                future.set_result(extract)

        try:
            pool.map(run, work)
        except BaseException:
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        return pool, dict(futures)

    def _first_cover_filing(
        self, cik: str, stamps: Mapping[str, SubmissionRecord]
    ) -> SubmissionRecord | None:
        """The stamped cover-page filing of `cik` with the earliest
        acceptance that carries a listing (`_cover_sources`' precedence walk,
        so a lag-window parse is the one `cover_pages` already makes)."""
        first: SubmissionRecord | None = None
        for record, payload in self._cover_sources(cik, stamps, count_missing=False):
            if record.accepted_at is None or not payload.listings:
                continue
            if first is None or (record.accepted_at, record.accession) < (
                first.accepted_at,
                first.accession,
            ):
                first = record
        return first

    def _filename_extract(
        self,
        cik: str,
        cache: dict[str, _FilenameExtract],
        record: SubmissionRecord,
        *,
        read_document: bool,
        prefetched: dict[tuple[str, bool], Future[_FilenameExtract]] | None = None,
    ) -> _FilenameExtract | None:
        """The cached extract of one accession, else fetched, cached and
        returned; `None` when the fetch failed (counted by `_guarded`, no
        cache entry, asked again next run) or the accession is quarantined.

        A `prefetched` future (#2932) stands in for the fetch, its result
        or its raise taken here in order exactly as the inline fetch's,
        except a rate-limit block's (`_prefetch_reusable`): a worker that
        found the block set sent nothing, and a `403`/`429` may have been
        raised at once because another thread was waiting the block out.
        Then every other prefetch is let finish first (a wait in progress
        ends, clearing the block on success), and this one is fetched here,
        one request at a time as before, with the sequential wait-out."""
        cached = _filename_cache_hit(cache, record, read_document)
        if cached is not None:
            self._note_cache_hit(record.accession)  # #610 policy 1, #3259
            return cached
        if self._is_quarantined(record.accession):
            self._quarantined_this_run.add(record.accession)
            self.quarantined += 1
            self.filename_incomplete_ciks.add(cik)
            return None
        fetch: Callable[[], _FilenameExtract] = partial(
            self._fetch_filename_extract, cik, record, read_document
        )
        future = prefetched.pop((record.accession, read_document), None) if prefetched else None
        if future is not None:
            if _prefetch_reusable(future):
                fetch = future.result
            else:
                wait_futures(list(prefetched.values()) if prefetched else [])
        extract = self._guarded(
            record.accession, record.form.removesuffix("/A"), fetch, record_5xx=False
        )
        if extract is None:
            self.filename_incomplete_ciks.add(cik)
        else:
            cache[record.accession] = extract
            self._save_filename_cache(cik, cache)
        return extract

    def _fetch_filename_extract(
        self, cik: str, record: SubmissionRecord, read_document: bool, *, on_worker: bool = False
    ) -> _FilenameExtract:
        """One accession's extract from its `index.json` (and, for a 10-K
        with an instance, its primary document's head). `on_worker` (#2932,
        a pool thread): raise `_FetchDeferred` instead of sending while
        SEC's rate-limit block is being waited out, so the pool is quiet
        then as the sequential fetch is, and the caller asks it in order."""
        if on_worker and edgar_raw.rate_limit_blocked():
            raise _FetchDeferred(record.accession)
        names = edgar_raw.filing_index(
            cik, record.accession, settings=self._settings, client=self._client
        )
        with self._count_lock:
            self.filename_index_fetches += 1
        if record.form in _DELISTING_FORMS:
            return _FilenameExtract(form25_exhibit_ticker(names), (), True)
        prefix = instance_prefix(names)
        if prefix is None or not read_document:
            return _FilenameExtract(prefix, (), False)
        cap = self._settings.edgar.filename_document_max_bytes
        if on_worker and edgar_raw.rate_limit_blocked():
            raise _FetchDeferred(record.accession)
        # The root copy, never an `xsl.../` rendering of it (as `_fetch_cover_page`).
        document = re.sub(r"^xsl[^/]*/", "", record.primary_document)
        head = edgar_raw.filing_document_head(
            cik,
            record.accession,
            document,
            max_bytes=cap,
            stop_when=_twelve_b_table_read,
            settings=self._settings,
            client=self._client,
        )
        with self._count_lock:
            self.filename_document_fetches += 1
        pairs = cover_12b_exchanges(head.decode("utf-8", "ignore"), max_bytes=cap)
        return _FilenameExtract(prefix, pairs, True)

    def _filename_cache_path(self, cik: str) -> Path:
        return self._cache / "filename" / f"v{FILENAME_VERSION}" / f"{cik}.json"

    def _load_filename_cache(self, cik: str) -> dict[str, _FilenameExtract]:
        try:
            data = json.loads(self._filename_cache_path(cik).read_bytes())
            if data["version"] != FILENAME_VERSION or data["cik"] != cik:
                raise ValueError("another version or CIK")
            return {
                str(accession): _FilenameExtract(
                    None if entry["name"] is None else str(entry["name"]),
                    tuple((str(title), str(exchange)) for title, exchange in entry["pairs"]),
                    entry.get("document_read") is True,
                )
                for accession, entry in data["records"].items()
            }
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}  # absent, truncated or another version: fetch again

    def _save_filename_cache(self, cik: str, cache: Mapping[str, _FilenameExtract]) -> None:
        data = {
            "version": FILENAME_VERSION,
            "cik": cik,
            "records": {
                accession: {
                    "name": e.name,
                    "pairs": [list(pair) for pair in e.pairs],
                    "document_read": e.document_read,
                }
                for accession, e in cache.items()
            },
        }
        edgar_raw.write_atomic(self._filename_cache_path(cik), json.dumps(data).encode("utf-8"))

    def _fsn_recorded_symbol_only(self, cik: str) -> dict[str, tuple[str, ...] | None]:
        """Per FSN accession of `cik`: the `symbol_only` tags its cache entry
        records, or `None` when the entry never recorded the field (written
        before #1624) or records something that is not a list of strings.
        Read from the raw file: the entry loader reads a missing field as
        no tag, and only the raw file tells "no tag" from "never recorded"."""
        try:
            records = json.loads(self._fsn_cache_path(cik).read_bytes())["records"]
            found: dict[str, tuple[str, ...] | None] = {}
            for accession, record in records.items():
                recorded = record.get("symbol_only")
                ok = isinstance(recorded, list) and all(isinstance(t, str) for t in recorded)
                found[accession] = tuple(recorded) if ok else None
            return found
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    # --- failure policy (T11h) -----------------------------------------------

    def _is_quarantined(self, accession: str) -> bool:
        """Whether `accession` failed identically on `edgar.max_filing_failures`
        consecutive counted days: no further request until its
        `failed_filings.json` entry is deleted by hand or `FAILURES_VERSION`
        changes. `accepted` does not lift a quarantine (plan T11h: "accepted
        per-document entries stay quarantined"), only `check_failures`'s
        thresholds."""
        entry = self._failure_store().get(accession)
        if entry is None or entry.get("kind") in ("collision", "transient"):
            # a collision counts toward the pair rule only; an SEC 5xx (#3814) is
            # SEC's outage, not the document's fault: asked again each run
            return False
        return bool(entry["count"] >= self._settings.edgar.max_filing_failures)

    def _guarded(
        self,
        accession: str,
        base_form: str,
        fn: Callable[[], _T],
        *,
        record_5xx: bool = True,
    ) -> _T | None:
        """`_isolated` for one document (an accession). `record_5xx=False`
        (the filename fetch, whose own #2932 policy fails a CIK closed on a 5xx
        or a transport error) lets those propagate as before."""
        return self._isolated(
            accession, fn, kind="document", base_form=base_form, record_5xx=record_5xx
        )

    def _isolated(
        self,
        key: str,
        fn: Callable[[], _T],
        *,
        kind: Literal["document", "cik"],
        base_form: str = "",
        record_5xx: bool = True,
        passthrough: tuple[type[Exception], ...] = (),
    ) -> _T | None:
        """Run one item's fetch/parse, recording its own failure and returning
        `None` instead of failing the run (#3822). What counts as one item's
        failure is `_item_failure`'s (a parser `ValueError`, a 404/410, a 5xx
        past the retries, a timeout); a 403/429 block, any other status, a
        path-safety trip and a local `OSError` propagate, as does any `passthrough`
        error (an undecodable body, which the caller records on
        `validation_failures`).

        `kind="document"` keys `key` as an accession and records it in
        `_pending_failures` (plan T11h's per-document share and cross-day
        rules judge it; it is attempted this run either way). `kind="cik"`
        keys `key` as a CIK and records it in `item_failed_ciks`, which the
        fence reads; the run fails closed on that share
        (`outage_reasons`) and on `edgar.filename_fetch_outage_ciks` failures
        in a row (`ItemOutageError`, an SEC outage). An answered item resets
        the streak."""
        document = kind == "document"
        if document:
            self._per_document_attempted.add(key)
        else:
            self._isolated_attempts += 1
        try:
            result = fn()
        except (httpx.HTTPStatusError, httpx.TransportError, ValueError) as error:
            message = _item_failure(error)
            if message is None or isinstance(error, passthrough):
                raise
            gone = isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (
                404,
                410,
            )
            if not record_5xx and not (gone or isinstance(error, ValueError)):
                raise  # the caller's own policy judges a 5xx or a transport error
            if document:
                transient = isinstance(error, httpx.TransportError) or (
                    isinstance(error, httpx.HTTPStatusError) and error.response.status_code >= 500
                )
                self._record_failure(
                    key, type(error).__name__, base_form, str(error), transient=transient
                )
                return None
            self._fail_item_cik(key, message, error)
            return None
        if document:
            self._succeeded_this_run.add(key)
        else:
            self._isolated_streak = 0
        return result

    def _fail_item_cik(self, cik: str, message: str, error: BaseException) -> None:
        """Record `cik`'s own item failure (#3822); raise `ItemOutageError`
        once the streak reaches `edgar.filename_fetch_outage_ciks`."""
        self._item_failed.setdefault(cik, self._stored_message(message))
        self._isolated_failures += 1
        self._isolated_streak += 1
        limit = self._settings.edgar.filename_fetch_outage_ciks
        if self._isolated_streak >= limit:
            raise ItemOutageError(
                f"EDGAR fetch stopped: {limit} items in a row failed past the retries "
                f"(edgar.filename_fetch_outage_ciks), an SEC outage; nothing failed is "
                f"cached, rerun once SEC answers; last: {cik} "
                f"{self._stored_message(message)}"
            ) from error

    @property
    def item_failed_ciks(self) -> dict[str, str]:
        """The CIKs whose own item failed this run (#3822), fenced by ingest:
        `_isolated`'s, and those whose input did not parse (a malformed
        companyfacts or submissions payload, recorded on `validation_failures`
        and tolerated under the share)."""
        failed = dict(self._item_failed)
        for cik in self.validation_failures.ciks:
            failed.setdefault(cik, "input did not parse")
        return failed

    def _note_cache_hit(self, accession: str) -> None:
        """A per-document cache hit: attempted (#610 policy 1) and parsed this
        run, like `_guarded`'s success, so a stored cross-day failure for it
        is not counted (#3259)."""
        self._per_document_attempted.add(accession)
        self._succeeded_this_run.add(accession)

    def _record_failure(
        self,
        accession: str,
        error_class: str,
        base_form: str,
        message: str,
        *,
        collision: bool = False,
        transient: bool = False,
    ) -> None:
        """Record one skipped failure for `record_failures()` to write later.
        `collision=True` (a `facts()` key withheld, not a fetch skipped) is
        excluded from `_check_per_document_group`'s numerator (plan T11h:
        "counts toward the (error class, base form) rule only")."""
        self._pending_failures[accession] = (error_class, base_form, message)
        if collision:
            self._collision_failures.add(accession)
        if transient:
            self._transient_failures.add(accession)
        self._update_failed_filings_count()

    def _update_failed_filings_count(self) -> None:
        self.failed_filings = len(self._pending_failures) + self._fsn_extraction_failures_this_run

    def _failure_store(self) -> dict[str, dict[str, Any]]:
        if self._failed_filings_cache is None:
            self._failed_filings_cache = self._load_failed_filings()
        return self._failed_filings_cache

    def _failed_filings_path(self) -> Path:
        return self._cache / "failed_filings.json"

    def _load_failed_filings(self) -> dict[str, dict[str, Any]]:
        """The failure store. Absent, or another `FAILURES_VERSION` (the
        documented way to retry everything): empty. Anything else that does
        not load raises, naming the file: the owner edits it by hand, and a
        typo must never silently lift every quarantine and `accepted` flag,
        nor be overwritten by the next commit (#275)."""
        path = self._failed_filings_path()
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"{path} does not load ({type(exc).__name__}); fix it by hand"
            ) from exc
        if not isinstance(data, dict):
            raise ValueError(f"{path} is not a JSON object; fix it by hand")
        if data.get("version") != FAILURES_VERSION:
            return {}
        entries = data.get("entries")
        if not isinstance(entries, dict) or not all(isinstance(v, dict) for v in entries.values()):
            raise ValueError(f"{path} has malformed entries; fix it by hand")
        return entries

    def _save_failed_filings(self, entries: Mapping[str, dict[str, Any]]) -> None:
        data = {"version": FAILURES_VERSION, "entries": dict(entries)}
        edgar_raw.write_atomic(self._failed_filings_path(), json.dumps(data).encode("utf-8"))

    def record_failures(self) -> None:
        """The `after_commit` hook (T11h): advances `failed_filings.json`'s
        consecutive-counted-day counts for this run's per-document failures
        (`_pending_failures`, messages included), and, for the EDGAR chunk,
        marks every still-uncommitted FSN manifest `committed: true`.

        Counts advance at most once per Eastern calendar day, the day read
        from the clock now (commit time). A second writer the same day is
        idempotent: an entry already advanced today is left alone. A
        different error message (or class) than the stored entry resets the
        count to 1 instead of incrementing it; `accepted` (set by hand) is
        preserved across an advance.
        """
        self._write_failure_store()
        if not self._sec_forms_chunk:
            for period in self._cached_fsn_periods():
                manifest = self._load_fsn_manifest(period)
                if manifest is not None and not manifest.get("committed", False):
                    manifest["committed"] = True
                    self._save_fsn_manifest(period, manifest)
        # The run is recorded: its in-memory failures and attempts end with it.
        self._pending_failures.clear()
        self._collision_failures.clear()
        self._transient_failures.clear()
        self._pre_floor_accessions.clear()
        self._per_document_attempted.clear()
        self._quarantined_this_run.clear()
        self._succeeded_this_run.clear()

    def record_failed_check(self) -> None:
        """Called by `ingest._prefetch` when `check_failures()` raised, on a
        non-dry run (#610 policy 2): writes this run's failures to
        `failed_filings.json` by the same counted-day rule as
        `record_failures()` (messages included, P4), so they can be
        quarantined and `accepted` although the run never commits. FSN
        manifests stay uncommitted (they keep being judged), and the
        in-memory state is kept: the run is not recorded as a success."""
        if self._pending_failures or self._succeeded_this_run:
            self._write_failure_store()

    def _write_failure_store(self) -> None:
        """Merge this run's failures into `failed_filings.json` under the
        lock, pruning accessions that parse now; counts advance at most once
        per Eastern day read from the clock now."""
        today = self._now().astimezone(_EASTERN).date().isoformat()
        with self._failed_filings_lock():
            # Re-read under the lock, never the copy loaded at the fetch pass:
            # an owner's hand edit (or another writer) since then is kept (#275).
            store = dict(self._load_failed_filings())
            for accession in self._pre_floor_accessions:
                store.pop(accession, None)  # #3814: no longer asked for: retired
            resolved = self._succeeded_this_run - self._pending_failures.keys()
            for accession in resolved - self._quarantined_this_run:
                # It parses now: the old failure is resolved. A quarantined one
                # stays (a header cache hit is not its cover parsing, #3259).
                store.pop(accession, None)
            self._merge_pending_failures(store, today)
            self._save_failed_filings(store)
        self._failed_filings_cache = store

    def _stored_message(self, message: str) -> str:
        """A failure message as written to disk (P4, #610): every configured
        secret redacted, control characters replaced, cut to
        `ingest.max_message_chars` (it is server- or filing-supplied text):
        `config.clean_message`, the run row's own cleaning (#629)."""
        return clean_message(message, self._settings)

    def _accepted(self, accession: str, error_class: str, message: str) -> bool:
        """Whether this run's failure of `accession` is `accepted`: only when
        its stored entry is accepted for this same error class and message
        hash (fail closed: a different failure is judged again)."""
        entry = self._failure_store().get(accession)
        return (
            entry is not None
            and bool(entry.get("accepted", False))
            and entry.get("error_class") == error_class
            and entry.get("message_hash") == _message_hash(message)
        )

    @contextlib.contextmanager
    def _failed_filings_lock(self) -> Iterator[None]:
        """An advisory lock around `failed_filings.json`'s read-merge-write."""
        lock_path = self._failed_filings_path().with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _merge_pending_failures(self, store: dict[str, dict[str, Any]], today: str) -> None:
        """This run's failures into `store`, by the counted-day rule."""
        for accession, (error_class, base_form, message) in self._pending_failures.items():
            message_hash = _message_hash(message)
            entry = store.get(accession)
            if entry is not None and entry.get("last_counted_day") == today:
                continue  # already advanced today
            same = (
                entry is not None
                and entry.get("error_class") == error_class
                and entry.get("message_hash") == message_hash
            )
            store[accession] = {
                "error_class": error_class,
                "base_form": base_form,
                "message_hash": message_hash,
                "message": self._stored_message(message),  # P4 (#610)
                "count": (entry["count"] + 1) if same and entry is not None else 1,
                "last_counted_day": today,
                # `accepted` was given for one error: a different one is reviewed again.
                "accepted": bool(entry.get("accepted", False)) if same and entry else False,
                "kind": (
                    "collision"
                    if accession in self._collision_failures
                    else "transient"
                    if accession in self._transient_failures
                    else "fetch"
                ),
            }

    def check_failures(self) -> None:
        """Called by `_prefetch` after the fetch pass, before the lock.
        Raises `FilingFailuresError` (the chunk fails, nothing written) when
        any of plan T11h's three rules fires; see the module docstring.

        The message then lists this run's per-document failures (and
        `facts()` collisions) that no `accepted` entry excuses (#578 part 3,
        owner option (a) on #808):
        their count, then the first `edgar.max_validation_listed` as
        `accession error_class/base_form: message`, each message cleaned
        (`_stored_message`). Whenever the check fails with such failures, dry
        run or not, the full list is written to a JSON file under
        `edgar.cache_dir/validation/`, named at the very start of the
        message, so the run row's `ingest.max_message_chars` cut keeps it
        whatever the reasons' length (#884); `failed_filings.json` (written
        on a non-dry run by `record_failed_check`) holds them too, and
        accepting one stays the hand edit there. The independent SEC forms
        chunk judges its own 13D failures without reusing EDGAR's counters."""
        if self._sec_forms_chunk:
            reasons = []
            reason = self._threshold_reason(
                "isolated CIK items", self._isolated_failures, self._isolated_attempts
            )
            if reason:
                reasons.append(reason)
            self._check_document_5xx(reasons)
            self._check_per_document_group(reasons)
            self._check_cross_day_pairs(reasons, forms=frozenset({"SC 13D", "SCHEDULE 13D"}))
            failed = self.item_failed_ciks
            if failed:
                limit = self._settings.edgar.max_validation_listed
                first = "; ".join(f"{cik} {m}" for cik, m in list(failed.items())[:limit])
                reasons.append(f"isolated item failures: {len(failed)} CIKs; first: {first}")
        else:
            reasons = [*self.outage_reasons(), *self.filing_reasons()]
        if reasons:
            full_list, listing = self._unaccepted_listing()
            raise FilingFailuresError(
                full_list
                + "; ".join(reasons)
                + f"; failure messages in {self._failed_filings_path()} (not on a dry run)"
                + f" and the FSN manifests under {self._fsn_root() / 'manifests'}"
                + listing
            )

    def begin_sec_forms_chunk(self) -> None:
        """Judge SEC forms separately from the earlier EDGAR chunk's failures."""
        self._sec_forms_chunk = True
        self.validation_failures = ValidationFailures(self._cache / "validation", self._clock)
        self._item_failed.clear()
        self._isolated_attempts = 0
        self._isolated_failures = 0
        self._isolated_streak = 0
        self._pending_failures.clear()
        self._collision_failures.clear()
        self._transient_failures.clear()
        self._pre_floor_accessions.clear()
        self._succeeded_this_run.clear()
        self._per_document_attempted.clear()
        self._quarantined_this_run.clear()
        self.failed_filings = 0

    def outage_reasons(self) -> list[str]:
        """The reasons `check_failures` raises for an outage, which no fence
        can excuse (#3550): too many filename fetches or FSN extractions
        failed, so the run's inputs are absent rather than a few bad filings."""
        reasons: list[str] = []
        self._check_filename_fetches(reasons)
        self._check_fsn_group(reasons)
        reason = self._threshold_reason(
            "isolated CIK items", self._isolated_failures, self._isolated_attempts
        )
        if reason:
            reasons.append(reason)
        self._check_document_5xx(reasons)
        return reasons

    def filing_reasons(self) -> list[str]:
        """The reasons `check_failures` raises for bad filings (#3550): the
        per-document share rule and the cross-day pair rule. `ingest` may
        fence the CIKs of this run's failed filings instead of failing."""
        reasons: list[str] = []
        self._check_per_document_group(reasons)
        self._check_cross_day_pairs(reasons)
        failed = self.item_failed_ciks
        if failed:  # #3822: tolerated under the share, but never written as if read
            limit = self._settings.edgar.max_validation_listed
            first = "; ".join(f"{cik} {m}" for cik, m in list(failed.items())[:limit])
            reasons.append(f"isolated item failures: {len(failed)} CIKs; first: {first}")
        return reasons

    def _unaccepted_listing(self) -> tuple[str, str]:
        """`check_failures`'s message parts for this run's unaccepted
        per-document failures: where their full list was written (the
        message's first part) and the bounded list (its last); both "" when
        there are none."""
        unaccepted = [
            (accession, error_class, base_form, message)
            for accession, (error_class, base_form, message) in sorted(
                self._pending_failures.items()
            )
            if not self._accepted(accession, error_class, message)
        ]
        if not unaccepted:
            return "", ""
        try:
            where = str(self._write_unaccepted_listing(unaccepted))
        except OSError as error:  # the check still fails, unlisted on disk
            where = self._stored_message(f"not written ({type(error).__name__}: {error})")
        limit = self._settings.edgar.max_validation_listed
        listed = "; ".join(
            self._stored_message(f"{accession} {error_class}/{base_form}: {message}")
            for accession, error_class, base_form, message in unaccepted[:limit]
        )
        return (
            f"full list of this run's {len(unaccepted)} unaccepted filing failures: {where}; ",
            f"; this run's unaccepted filing failures (per-document and fact collisions): "
            f"{len(unaccepted)}, first {min(limit, len(unaccepted))}: {listed}",
        )

    def _write_unaccepted_listing(self, unaccepted: Sequence[tuple[str, str, str, str]]) -> Path:
        """Write every one of `check_failures`'s unaccepted failures to a new
        JSON file under `edgar.cache_dir/validation/` (beside the input
        validation gate's lists) and return its path (#884): a dry run
        writes no `failed_filings.json`, and the message lists only the
        first `edgar.max_validation_listed`. Messages are cleaned as on
        disk elsewhere (`_stored_message`)."""
        now = self._now()
        path = (
            self._cache / "validation" / f"filing-failures-{now.strftime('%Y%m%dT%H%M%S%fZ')}.json"
        )
        payload = {
            "version": FILING_FAILURES_LIST_VERSION,
            "written_at": now.isoformat(),
            "failures": [
                {
                    "accession": accession,
                    "error_class": error_class,
                    "base_form": base_form,
                    "message": self._stored_message(message),
                }
                for accession, error_class, base_form, message in unaccepted
            ],
        }
        edgar_raw.write_atomic(path, json.dumps(payload, indent=1).encode("utf-8"))
        return path.resolve()

    def _threshold_reason(self, label: str, failures: int, denominator: int) -> str | None:
        min_n = self._settings.edgar.min_failed_filings
        max_share = self._settings.edgar.max_failed_filing_share
        if failures >= min_n and denominator > 0 and failures / denominator > max_share:
            share = failures / denominator
            return (
                f"{label}: {failures} failures of {denominator} attempted "
                f"({share:.1%}, over {max_share:.1%})"
            )
        return None

    def _check_fsn_group(self, reasons: list[str]) -> None:
        """FSN's denominator is every served-form accession (`accessions_served`
        plus `accessions_failed`) of every period whose manifest is still
        uncommitted, not only those extracted this run."""
        failures = denominator = 0
        for period in self._cached_fsn_periods():
            manifest = self._load_fsn_manifest(period)
            if manifest is None or manifest.get("committed", False):
                continue
            served = manifest.get("accessions_served", [])
            failed = manifest.get("accessions_failed", [])
            denominator += len(served) + len(failed)
            failures += sum(1 for f in failed if not f.get("accepted", False))
        reason = self._threshold_reason("FSN extraction", failures, denominator)
        if reason:
            reasons.append(reason)

    def _check_document_5xx(self, reasons: list[str]) -> None:
        """#3814 review: persistent SEC 5xx on documents, over the same share
        as the per-document rule, is an outage (the run's inputs are absent),
        never fenced; an isolated 5xx stays a fenceable document failure."""
        failures = sum(
            1
            for accession, (error_class, _form, message) in self._pending_failures.items()
            if accession in self._transient_failures
            and not self._accepted(accession, error_class, message)
        )
        reason = self._threshold_reason(
            "document fetches failing with SEC 5xx",
            failures,
            len(self._per_document_attempted | self._quarantined_this_run),
        )
        if reason:
            reasons.append(reason)

    def _check_per_document_group(self, reasons: list[str]) -> None:
        """Per-document's denominator is the accessions fetched or read from
        the per-document cache this run (#610 policy 1; a co-registrant's
        cached copy, `entity_cik != cik`, counts too), plus the quarantined
        accessions it skipped; a quarantined accession counts as a failure
        unless its entry is `accepted` (a failed check can quarantine, #610
        policy 2, and quarantine never excuses on its own). A `facts()`
        collision counts toward `_check_cross_day_pairs` only, never here. A
        pending failure is excused only by an entry accepted for its same
        error class and message."""
        failures = sum(
            1
            for accession, (error_class, _form, message) in self._pending_failures.items()
            if accession not in self._collision_failures
            and not self._accepted(accession, error_class, message)
        )
        # A quarantined accession is a failure no request re-checked this run:
        # it counts unless its stored entry is accepted (#610 review), even when
        # another of its documents (a cached header) put it in the attempted
        # set; one this run already failed is counted above, never twice.
        store = self._failure_store()
        failures += sum(
            1
            for accession in self._quarantined_this_run - self._pending_failures.keys()
            if not store.get(accession, {}).get("accepted", False)
        )
        denominator = len(self._per_document_attempted | self._quarantined_this_run)
        reason = self._threshold_reason("per-document", failures, denominator)
        if reason:
            reasons.append(reason)

    def _check_filename_fetches(self, reasons: list[str]) -> None:
        """#2932: the run fails when more than
        `edgar.filename_fetch_max_failed_share` of the CIKs that sent a
        filename fetch this run (a fully cached CIK is not counted, so a
        mostly cached build cannot dilute an outage) failed past the retries (an outage, never
        hidden as a few incomplete CIKs); the first CIKs are named."""
        failed = self.filename_fetch_failed_ciks
        asked = len(self._filename_ciks_asked)
        share = self._settings.edgar.filename_fetch_max_failed_share
        if not failed or len(failed) <= share * asked:
            return
        limit = self._settings.edgar.max_validation_listed
        first = "; ".join(f"{cik} {message}" for cik, message in list(failed.items())[:limit])
        reasons.append(
            f"filename fetch incomplete: {len(failed)} of {asked} CIKs, over "
            f"edgar.filename_fetch_max_failed_share {share:g}; first: {first}"
        )

    def _check_cross_day_pairs(
        self, reasons: list[str], *, forms: frozenset[str] | None = None
    ) -> None:
        """One (error class, base form) pair with at least
        `edgar.min_failed_filings` distinct accessions, `accepted: true`
        entries excluded, across `failed_filings.json` and this run's
        not-yet-recorded failures. FSN manifest failures are not pooled here
        (#610 policy 3): `_check_fsn_group`'s share rule alone judges them."""
        pairs: dict[tuple[str, str], set[str]] = defaultdict(set)
        store = self._failure_store()
        for accession, entry in store.items():
            if forms is not None and entry["base_form"] not in forms:
                continue
            if accession in self._pending_failures:
                continue  # judged below, by this run's own error
            if accession in self._pre_floor_accessions:
                continue  # #3814: skipped before the floor, retired on write
            if (
                accession in self._succeeded_this_run
                and accession not in self._quarantined_this_run
                and entry.get("kind") != "collision"
            ):
                continue  # re-parsed this run: a write prunes it (#3240); a collision stays
            if not entry.get("accepted", False):
                pairs[(entry["error_class"], entry["base_form"])].add(accession)
        for accession, (error_class, base_form, message) in self._pending_failures.items():
            if forms is not None and base_form not in forms:
                continue
            if not self._accepted(accession, error_class, message):
                pairs[(error_class, base_form)].add(accession)
        min_n = self._settings.edgar.min_failed_filings
        for (error_class, base_form), accessions in pairs.items():
            if len(accessions) >= min_n:
                reasons.append(
                    f"{error_class}/{base_form}: {len(accessions)} accessions across days"
                )

    # --- facts (T11e) ---------------------------------------------------------

    def facts(self, cik: str, names: Sequence[str]) -> list[FactRecord]:
        """Facts named in `names` for `cik`: company facts (undimensioned, from
        `companyfacts.zip` or the per-CIK API, cached by `_facts_cache_key`)
        plus the per-class shares of the CIK's cover pages (FSN rows and
        lag-window per-document parses, the `_cover_sources` walk), every
        record stamped at read time from `_load_stamps(cik)`.

        **Dating** (owner decision 2026-09-26, #242), per accession: a
        per-document record keeps its cover date; an FSN share takes the
        company-facts `end` of the same accession and fact name when there is
        one (a cover has one date context), else
        `min(ddate, accepted_at in New York)`, so a date never falls after
        the fact became known (FSN's `ddate` is a rounded month end).

        **De-duplication across sources** on (accession, fact name, class
        member): a per-document parse wins over company facts, which win over
        FSN; every source's records keep their own `as_of_date` keys within
        the winner; the same key with different values in two sources (FSN
        compared at its 4 decimal places, #610 X1), or a NaN or infinite
        value in any source, even the only one (#749), is a collision (T11h):
        only that (accession, fact name, class member) key
        is withheld, recorded under the accession's base form, and it counts
        toward `check_failures`'s cross-day (error class, base form) rule
        only; the accession's other facts are still served.
        """
        _validate_cik(cik)
        self._ensure_fsn()
        wanted = set(names)
        stamps = self._read_stamps(cik)
        company = self._company_facts(cik, stamps, wanted)  # accession -> unstamped facts
        by_key: dict[tuple[str, str, str], dict[str, list[_CachedFact]]] = {}

        def put(accession: str, source: str, fact: _CachedFact) -> None:
            key = (accession, fact.fact_name, fact.class_member)
            by_key.setdefault(key, {}).setdefault(source, []).append(fact)

        for accession, facts in company.items():
            for fact in facts:
                put(accession, "company", fact)
        for record, payload in self._cover_sources(cik, stamps, count_missing=False):
            if isinstance(payload, _CachedCoverPage):
                for fact in payload.facts:
                    if fact.fact_name in wanted:
                        put(record.accession, "document", fact)
                continue
            if _FSN_SHARES_TAG not in wanted or record.accepted_at is None:
                continue
            ends = {
                f.as_of_date
                for f in company.get(record.accession, ())
                if f.fact_name == _FSN_SHARES_TAG
            }
            eastern = record.accepted_at.astimezone(_EASTERN).date()
            for share in payload.shares:
                as_of = max(ends) if ends else min(share.as_of_date, eastern)
                put(
                    record.accession,
                    "fsn",
                    _CachedFact(_FSN_SHARES_TAG, as_of, share.class_member, share.value),
                )

        out: list[FactRecord] = []
        for (accession, fact_name, member), sources in by_key.items():
            label = f"{accession}: {fact_name} {member or 'undimensioned'}"
            base_form = stamps[accession].form.removesuffix("/A")
            try:
                dated: dict[str, dict[date, float]] = {}
                for source, facts in sources.items():
                    for fact in facts:
                        if not math.isfinite(fact.value):
                            # #749: a key only one source supplies is never
                            # compared by `_same_value`, so check it here.
                            raise ValueError(
                                f"{label} {source} value on {fact.as_of_date} is not finite"
                            )
                        held = dated.setdefault(source, {}).setdefault(fact.as_of_date, fact.value)
                        if held != fact.value:  # one source, one date, two values
                            raise ValueError(
                                f"{label} has two {source} values on {fact.as_of_date}"
                            )
                for a, b in itertools.combinations(sorted(dated), 2):
                    common = dated[a].keys() & dated[b].keys()
                    if common:  # comparable dates must agree, value for value
                        clash = [
                            d for d in common if not _same_value(a, dated[a][d], b, dated[b][d])
                        ]
                        if clash:
                            days = ", ".join(d.isoformat() for d in sorted(clash))
                            raise ValueError(f"{label} differs between {a} and {b} on {days}")
                    elif not any(
                        _same_value(a, x, b, y)
                        for x in dated[a].values()
                        for y in dated[b].values()
                    ):
                        raise ValueError(f"{label} differs between {a} and {b}: no value in common")
            except ValueError as error:
                # T11h: a collision withholds only this key, never the whole
                # accession; recorded under its base form for the cross-day
                # rule only, never `_check_per_document_group`'s numerator.
                self._record_failure(
                    accession, type(error).__name__, base_form, str(error), collision=True
                )
                continue
            winner = next(s for s in ("document", "company", "fsn") if s in sources)
            accepted_at = stamps[accession].accepted_at
            if accepted_at is None:  # every source above is stamped; a bug otherwise
                raise RuntimeError(f"{label} reached the output without a stamp")
            for as_of, value in dated[winner].items():
                out.append(FactRecord(cik, fact_name, as_of, member, value, accession, accepted_at))
        out.sort(
            key=lambda f: (f.accepted_at, f.accession, f.fact_name, f.class_member, f.as_of_date)
        )
        if "EntityCommonStockSharesOutstanding" in wanted:
            self._shares_seen[cik] = {
                record.accession
                for record in out
                if record.fact_name == "EntityCommonStockSharesOutstanding"
            }
        return out

    def statement_facts(self, cik: str) -> list[StatementFactRecord]:
        """As-filed statement facts (amendment 2026-10-03, #660; module
        docstring "Statement facts"): `[]` with no I/O while
        `edgar.statement_facts_enabled` is off; otherwise the CIK's cached
        entries stamped at read time, in the parser's order."""
        _validate_cik(cik)
        if not self._settings.edgar.statement_facts_enabled:
            return []
        self._ensure_fsn()
        stamps = self._read_stamps(cik)
        cached = self._statement_cache(cik, stamps)
        if cached is None:
            return []  # no stamped cover-form accession: nothing asked, as `facts`
        records, conflicts, unstampable, late = self._stamp_statement(cik, cached, stamps)
        seen = self._shares_seen.get(cik, set())
        parsed = {record.accession for record in records if record.accepted_at is not None}
        reached = self._statement_filled.get(cik, "").partition("|")[0]
        reached_stamp = stamps.get(reached)
        forms = set(self._settings.edgar.statement_forms)
        trailing = {
            accession
            for accession in seen - parsed
            if (stamp := stamps.get(accession)) is not None
            and stamp.accepted_at is not None
            and stamp.form in forms
            and reached_stamp is not None
            and reached_stamp.accepted_at is not None
            and stamp.accepted_at > reached_stamp.accepted_at
        }
        missing = {
            accession
            for accession in seen - parsed - trailing
            if (stamp := stamps.get(accession)) is not None
            and stamp.accepted_at is not None
            and stamp.form in forms
        }
        old_trailing = self._statement_trailing.get(cik, set())
        self.statement_payload_trails += len(trailing) - len(old_trailing)
        self._statement_trailing[cik] = trailing
        previous = self._statement_missing.get(cik, set())
        self.statement_no_parsed_rows += len(missing) - len(previous)
        self._statement_missing[cik] = missing
        old_conflicts, old_unstampable, old_late = self._statement_read_counts.get(cik, (0, 0, 0))
        self.statement_conflicts += len(conflicts) - old_conflicts
        self.statement_unstampable += unstampable - old_unstampable
        self.statement_malformed += late - old_late
        self._statement_read_counts[cik] = (len(conflicts), unstampable, late)
        # #1566: the read restores what this CIK lists exactly as it restores this
        # CIK's counts above -- the keys the ingest reads are the final read's, so
        # a conflict a same-run refresh resolved no longer withholds the derived
        # gross profit its accession would otherwise carry.
        previous_keys = self._statement_conflict_keys.get(cik, ())
        self._statement_conflict_keys[cik] = tuple(conflicts)
        if set(previous_keys) != set(conflicts):
            # #1566: the run's list is rebuilt from the per-CIK map, so a key two
            # CIKs list stays while either CIK's final read carries it -- the
            # refresh that resolves it for one must not drop it for the other,
            # whose withheld key it still is -- in first-read order.
            self.statement_conflict_keys = list(
                dict.fromkeys(
                    key for keys in self._statement_conflict_keys.values() for key in keys
                )
            )
        return records

    def _statement_cache_path(self, cik: str) -> Path:
        return self._cache / "statement_facts" / f"v{STATEMENT_VERSION}" / f"{cik}.json"

    def _statement_key(self, accession: str) -> str:
        """The statement cache key: `accession` and a digest of the
        configured tags (with their order, the precedence) and units."""
        edgar = self._settings.edgar
        parts: list[Any] = [edgar.statement_tags, edgar.statement_units]
        if edgar.statement_fact_units:  # #2826: only when set, so every old key holds
            parts.append(edgar.statement_fact_units)
        config = json.dumps(parts)
        return f"{accession}|{hashlib.sha256(config.encode('utf-8')).hexdigest()[:16]}"

    def _statement_cache(
        self, cik: str, stamps: Mapping[str, SubmissionRecord]
    ) -> StatementFactsParse | None:
        """`cik`'s unstamped statement entries: the cache file when it was
        filled this run (never a request) or its key is current, else
        parsed from the company-facts payload; `None` with no stamped
        cover-form accession."""
        path = self._statement_cache_path(cik)
        latest = self._facts_cache_key(stamps, set(self._settings.edgar.cover_page_forms))
        if latest is None:
            return None
        key = self._statement_key(latest)
        written = self._statement_filled.get(cik)
        if written is not None and self._statement_requested.get(cik) == key:
            cached = _load_statement_cache(path, cik, written)
            if cached is None:
                raise RuntimeError(f"{path}: filled this run but no longer reads")
            return cached
        cached = _load_statement_cache(path, cik, key)
        if cached is not None:
            self._statement_filled[cik] = key
            self._statement_requested[cik] = key
            self._set_statement_parse_counts(cik, 0, 0, 0)
            return cached
        if self._statement_backfill and self._absent_and_empty(cik, path, stamps[latest]):
            # #2837: the zip lacks the CIK and its cached result for this
            # latest accession is already empty: written as that 404 was.
            if cik not in self._absent_carried:
                self._absent_carried.add(cik)
                self.statement_absent_carried += 1
            return self._fill_statement_cache(cik, stamps, latest, None, True, None)
        payload, complete, origin = self._company_facts_payload(cik, latest)
        return self._fill_statement_cache(cik, stamps, latest, payload, complete, origin)

    def _fill_statement_cache(
        self,
        cik: str,
        stamps: Mapping[str, SubmissionRecord],
        latest: str,
        payload: Any | None,
        complete: bool,
        origin: str | None,
    ) -> StatementFactsParse:
        """Parse `payload` into `cik`'s statement cache and write it, keyed
        by `latest` when the payload holds it, else by the latest stamped
        cover-form accession it reached; count the parse-time skips (module
        docstring: co-registrant accessions and the end-after-acceptance
        rule are left to the read). A payload that does not parse is
        recorded under `origin` and cached empty under a key no run matches."""
        edgar = self._settings.edgar
        tags, forms, units = edgar.statement_tags, edgar.statement_forms, edgar.statement_units
        fact_units = edgar.statement_fact_units
        # Forms filter the counting parse; the acceptance check is the read's.
        unaccepted = {a: replace(r, accepted_at=None) for a, r in stamps.items()}

        def parse() -> tuple[StatementFactsParse, StatementFactsParse, bool] | None:
            if payload is None:  # no XBRL facts at all, or recorded upstream
                return None
            entries = parse_statement_facts(payload, tags, forms, units, {}, fact_units)
            own = _without_accessions(payload, tags, self._statement_foreign(cik))
            return (
                entries,
                parse_statement_facts(own, tags, forms, units, unaccepted, fact_units),
                _carries_a_tag(payload, tags),
            )

        empty = StatementFactsParse((), (), 0, 0)
        if origin is None:
            parsed = parse()
        else:  # #578: a payload `parse_statement_facts` refuses is recorded, absent
            parsed = self.validation_failures.collect(origin, f"CIK{cik}.json", parse)
        if parsed is None:
            entries = empty
            reached = latest if complete and payload is None else ""
            non_usd, malformed, none = 0, 0, 0
        else:
            entries, stamped, carries = parsed
            non_usd, malformed, none = stamped.non_unit, stamped.malformed, int(not carries)
            reached = latest if complete else _reached(payload, stamps, edgar.cover_page_forms)
        self._set_statement_parse_counts(cik, non_usd, malformed, none)
        key = self._statement_key(reached)
        data = {
            "version": STATEMENT_VERSION,
            "cik": cik,
            "key": key,
            "records": [_statement_record_to_json(r) for r in entries.records],
            "conflicts": [_statement_conflict_to_json(c) for c in entries.conflicts],
        }
        _write_keyed_cache(self._statement_cache_path(cik), data)
        self._statement_filled[cik] = key
        self._statement_requested[cik] = self._statement_key(latest)
        return entries

    def _set_statement_parse_counts(
        self, cik: str, non_usd: int, malformed: int, none: int
    ) -> None:
        """Replace this CIK's parse contribution after a cache refresh."""
        old_non_usd, old_malformed, old_none = self._statement_parse_counts.get(cik, (0, 0, 0))
        self.statement_non_usd += non_usd - old_non_usd
        self.statement_malformed += malformed - old_malformed
        self.statement_none += none - old_none
        self._statement_parse_counts[cik] = (non_usd, malformed, none)

    def _stamp_statement(
        self, cik: str, cached: StatementFactsParse, stamps: Mapping[str, SubmissionRecord]
    ) -> tuple[list[StatementFactRecord], list[StatementConflict], int, int]:
        """Stamp cached entries from `stamps` (module docstring): the kept
        records, the kept conflicts, how many records an accession settled
        as unstampable dropped, and how many records and conflicts of a
        kept form were dropped for ending after their acceptance date."""
        forms = frozenset(self._settings.edgar.statement_forms)
        foreign = self._statement_foreign(cik)
        unstampable = 0

        def late(accession: str, end: date) -> bool:
            """A stamped, kept-form, own accession's entry ending after acceptance."""
            record = stamps.get(accession)
            if record is None or record.accepted_at is None or record.form not in forms:
                return False
            return not foreign(accession) and end > record.accepted_at.astimezone(_EASTERN).date()

        def kept(accession: str, end: date) -> bool:
            record = stamps.get(accession)
            if foreign(accession):
                return False
            if record is None:
                return True  # no stamp record yet: emitted unstamped, for the hold rule
            if record.form not in forms or record.accepted_at is None:
                return False
            return end <= record.accepted_at.astimezone(_EASTERN).date()

        records: list[StatementFactRecord] = []
        for r in cached.records:
            if kept(r.accession, r.period_end):
                records.append(r)
                continue
            stamp = stamps.get(r.accession)
            settled = stamp is not None and stamp.accepted_at is None and stamp.form in forms
            if settled and not foreign(r.accession):
                unstampable += 1
        conflicts = [c for c in cached.conflicts if kept(c.accession, c.period_end)]
        dropped_late = sum(late(r.accession, r.period_end) for r in cached.records) + sum(
            late(c.accession, c.period_end) for c in cached.conflicts
        )
        latest: dict[tuple[str, str, int], date] = {}
        items: list[StatementFactRecord | StatementConflict] = [*records, *conflicts]
        for item in items:
            group = (item.accession, item.fact_name, duration_class(item.period_days))
            latest[group] = max(latest.get(group, item.period_end), item.period_end)
        out: list[StatementFactRecord] = []
        for r in records:
            stamp = stamps.get(r.accession)
            out.append(
                replace(
                    r,
                    form="" if stamp is None else stamp.form,
                    accepted_at=None if stamp is None else stamp.accepted_at,
                    comparative=r.period_end
                    < latest[(r.accession, r.fact_name, duration_class(r.period_days))],
                )
            )
        out.sort(
            key=lambda r: (
                r.accepted_at is None,
                r.accepted_at or datetime.min.replace(tzinfo=UTC),
                r.accession,
                r.fact_name,
                r.period_end,
                r.period_days,
            )
        )
        return out, conflicts, unstampable, dropped_late

    def _statement_foreign(self, cik: str) -> Callable[[str], bool]:
        """The co-registrant filters of `_company_facts` for `cik`'s
        statement entries, as a memoised accession predicate."""
        fsn_cache = self._load_fsn_cache(cik)
        verdicts: dict[str, bool] = {}

        def foreign(accession: str) -> bool:
            if accession not in verdicts:
                cover = self._load_cover_cache(accession)
                verdicts[accession] = (
                    accession in self._fsn_extracted_accessions and accession not in fsn_cache
                ) or (cover is not None and cover.entity_cik != cik)
            return verdicts[accession]

        return foreign

    def _facts_cache_key(
        self, stamps: Mapping[str, SubmissionRecord], cover_forms: set[str]
    ) -> str | None:
        """The CIK's latest stamped accession whose base form is a cover form:
        company facts are re-fetched only when it changes (a new 10-K/A
        invalidates the cache; an 8-K does not)."""
        latest = [
            r
            for r in stamps.values()
            if r.accepted_at is not None and r.form.removesuffix("/A") in cover_forms
        ]
        if not latest:
            return None
        return max(latest, key=lambda r: (r.accepted_at, r.accession)).accession

    def _company_facts(
        self, cik: str, stamps: Mapping[str, SubmissionRecord], wanted: set[str]
    ) -> dict[str, list[_CachedFact]]:
        """`cik`'s company facts named in `wanted`, per accession, stamped
        only when the accession has a stamp (an unstamped one is absent, then
        present once its stamp arrives). Cached under `PARSER_VERSION` by
        `_facts_cache_key`; a CIK with no cover-form accession makes no request."""
        latest = self._facts_cache_key(stamps, set(self._settings.edgar.cover_page_forms))
        if latest is None:
            return {}
        key = _facts_key(latest, wanted)
        path = self._cache / "facts" / f"v{PARSER_VERSION}" / f"{cik}.json"
        cached = self._facts_memo.get((cik, key))
        if cached is None:  # an empty memo is an answer too: asked once per run (#578)
            cached = _load_facts_cache(path, cik, key)
        if cached is None:
            payload, complete, origin = self._company_facts_payload(cik, latest)

            def parse() -> _FactsCache:
                if payload is None:  # T11h/T11e: no XBRL facts at all; not a filing failure
                    return []
                return [
                    (f.fact_name, f.accession, f.as_of_date, f.value)
                    for f in parse_company_facts(payload, wanted, _EveryAccession()).facts
                ]

            recorded = False
            if origin is not None:  # #578: a payload that does not parse is recorded, absent
                parsed = self.validation_failures.collect(origin, f"CIK{cik}.json", parse)
                cached, complete = ([], False) if parsed is None else (parsed, complete)
                recorded = parsed is None
            else:
                cached = parse()
            self._facts_memo[cik, key] = cached  # one fetch per CIK per run, cached or not
            statement_path = self._statement_cache_path(cik)
            if (
                self._settings.edgar.statement_facts_enabled
                and self._statement_requested.get(cik) != self._statement_key(latest)
                and _cached_key(statement_path, cik, STATEMENT_VERSION)
                != self._statement_key(latest)
            ):  # T77a: the one payload read serves the statement cache too
                if recorded:  # absent for both caches, and recorded once only
                    self._fill_statement_cache(cik, stamps, latest, None, False, None)
                else:
                    self._fill_statement_cache(cik, stamps, latest, payload, complete, origin)
            if complete:  # else the payload trails the latest filing: fetch again next run
                rows = [[n, a, d.isoformat(), v] for n, a, d, v in cached]
                data = {"version": PARSER_VERSION, "cik": cik, "key": key, "facts": rows}
                _write_keyed_cache(path, data)
        fsn_cache = self._load_fsn_cache(cik)
        # (accession, name, capped date) -> [(value, dated after acceptance)]
        kept: dict[tuple[str, str, date], list[tuple[float, bool]]] = {}
        for name, accession, as_of, value in cached:
            record = stamps.get(accession)
            if record is None or record.accepted_at is None or name not in wanted:
                continue
            if accession in self._fsn_extracted_accessions and accession not in fsn_cache:
                continue  # FSN holds it under another CIK: a co-registrant's combined filing
            cover = self._load_cover_cache(accession)
            if cover is not None and cover.entity_cik != cik:
                continue  # the per-document parse names another entity
            eastern = record.accepted_at.astimezone(_EASTERN).date()
            capped = min(as_of, eastern)  # an XBRL date typo never dates a fact after its stamp
            kept.setdefault((accession, name, capped), []).append((value, as_of > eastern))
        out: dict[str, list[_CachedFact]] = {}
        for (accession, name, capped), values in kept.items():
            reported = {value for value, after in values if not after}
            if reported and any(after and v not in reported for v, after in values):
                # #610 X2 (owner, 2026-10-02): capping made a value dated after
                # acceptance collide with one the filing reports on that date;
                # drop the later-dated one, keep what the filing reports.
                self.facts_capped_dropped.add((accession, name, capped))
                values = [(v, after) for v, after in values if not after or v in reported]
            for value, _after in values:
                out.setdefault(accession, []).append(_CachedFact(name, capped, "", value))
        return out

    def _stale_fact_caches(self) -> int:
        """Stamped CIKs whose facts cache, or (only while the switch is on,
        #660) statement cache, is not keyed by their latest cover-form
        accession: the bulk decision's count."""
        self._maybe_use_stored_index()
        statements = self._settings.edgar.statement_facts_enabled
        cover_forms = set(self._settings.edgar.cover_page_forms)
        stale = 0
        if self._index_conn is not None and self._index_touched_ciks is None:
            # A full repair takes the bulk zip without scanning every stamps file.
            return self._settings.edgar.bulk_stamp_threshold_ciks + 1
        if self._index_conn is not None:
            assert self._index_touched_ciks is not None
            ciks: Iterable[str] = self._index_touched_ciks
        else:
            ciks = (path.stem for path in self._stamps_path("0").parent.glob("*.json"))
        for other in ciks:
            if not _CIK_PATTERN.fullmatch(other):
                continue  # not a stamps file
            other_latest = self._facts_cache_key(self._read_stamps(other), cover_forms)
            if other_latest is None:
                continue
            cache = self._cache / "facts" / f"v{PARSER_VERSION}" / f"{other}.json"
            if _cached_latest(cache, other) != other_latest or (
                statements
                and _cached_key(self._statement_cache_path(other), other, STATEMENT_VERSION)
                != self._statement_key(other_latest)
            ):
                stale += 1
        return stale

    def _decide_facts_bulk(self) -> None:
        """Open `companyfacts.zip` (or choose the per-CIK API) once per run:
        the stamping rule `_company_facts_payload` documents."""
        if self._facts_bulk is not None:
            return
        if (
            self._reuse_cached
            or self._stale_fact_caches() > self._settings.edgar.bulk_stamp_threshold_ciks
        ):
            path = edgar_raw.bulk_company_facts(
                settings=self._settings, client=self._client, reuse_cached=self._reuse_cached
            )
            self._facts_bulk = (path, frozenset(self._facts_zip_names(path)))
        else:
            self._facts_bulk = False

    def _close_facts_zip(self) -> None:
        """Close the shared `companyfacts.zip` handle (#4027)."""
        with self._facts_zip_lock:
            if self._facts_zip is not None:
                self._facts_zip.close()
            self._facts_zip = None
            self._facts_zip_stamp = None

    def _facts_zip_handle(self, path: Path) -> zipfile.ZipFile:
        """The open bulk zip (#4027), reopened when the file's mtime or size
        changed since it was opened (a new bulk download mid-run). The caller
        holds `_facts_zip_lock`."""
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        if self._facts_zip is None or self._facts_zip_stamp != stamp:
            if self._facts_zip is not None:
                self._facts_zip.close()
                self._facts_zip = None
            self._facts_zip = zipfile.ZipFile(path)
            self._facts_zip_stamp = stamp
        return self._facts_zip

    def _facts_zip_names(self, path: Path) -> list[str]:
        with self._facts_zip_lock:
            return self._facts_zip_handle(path).namelist()

    def _facts_zip_read(self, path: Path, name: str) -> bytes:
        """One member of the bulk zip, read through the shared handle."""
        with self._facts_zip_lock:
            return self._facts_zip_handle(path).read(name)

    def _absent_and_empty(self, cik: str, path: Path, latest: SubmissionRecord) -> bool:
        """#2837: whether the cached zip, built at or after `latest`'s
        acceptance, has no member for `cik`, and its statement cache file
        holds no record and no conflict under `latest` (any tag digest).
        SEC then had no XBRL facts for the CIK through `latest`, so the empty
        file is the per-CIK API's 404 or empty object, not a payload that
        carried none of the old tags. A file under another accession (a
        newer filing), or an unparsed payload's (keyed by no accession),
        does not qualify; nor does a zip built before `latest` (its facts
        may postdate the zip)."""
        self._decide_facts_bulk()
        if not isinstance(self._facts_bulk, tuple) or f"CIK{cik}.json" in self._facts_bulk[1]:
            return False
        built = edgar_raw.bulk_built_at(self._facts_bulk[0])
        if built is None or latest.accepted_at is None or built < latest.accepted_at:
            return False
        try:
            data = json.loads(path.read_bytes())
            return bool(
                data["version"] == STATEMENT_VERSION
                and data["cik"] == cik
                and str(data["key"]).partition("|")[0] == latest.accession
                and data["records"] == []
                and data["conflicts"] == []
            )
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _company_facts_payload(self, cik: str, latest: str) -> tuple[Any | None, bool, str | None]:
        """The raw company-facts payload, whether it already holds
        `latest` (the filing the cache is keyed by) and the validation input
        it came from (`_FACTS_MEMBER`, `_FACTS_API`, or `None` with no
        payload): from one
        `companyfacts.zip` when more than `edgar.bulk_stamp_threshold_ciks`
        stamped CIKs need a fetch (the stamping rule), else the per-CIK API;
        a CIK the zip lacks, or whose zip payload trails `latest` (the zip is
        rebuilt nightly), falls back to the API. A payload for another CIK
        is recorded (below). A 404 from the per-CIK API (T11h, T11e's leftover: many
        issuers have no XBRL facts at all) is **not** a filing failure: the
        payload is `None`, complete `True` (an empty result is cached). An
        API 200 whose payload is an empty object (#576: SEC's answer for the
        CIKs whose zip member is `{}`) is handled exactly like that 404 and
        counted on `facts_api_empty`; any other payload without `cik` or
        `facts` is recorded (below). A payload that has `facts` but no `cik` (#599:
        SEC ships this shape for a few CIKs, identically from the zip and the
        API) is identified by the CIK it was requested under (the zip member
        name, or the API URL) rather than treated as absent, and counted on
        `facts_bulk_keyless`/`facts_api_keyless`; a `cik` that is present but
        differs is recorded.

        A zip member or API payload that does not parse (not JSON, or
        another CIK's facts, or missing the fields `_holds_accession` reads)
        is recorded on `.validation_failures` (#578 parts 2 and 3) and is
        absent for this run: no facts from company facts and nothing cached;
        for a zip member the per-CIK API is not asked, since its answer would
        likely share the shape (#599). The caller records a payload that
        `parse_company_facts` refuses the same way, under its origin."""
        self._decide_facts_bulk()
        bulk_payload: Any | None = None
        if isinstance(self._facts_bulk, tuple) and f"CIK{cik}.json" in self._facts_bulk[1]:
            bulk_path = self._facts_bulk[0]

            def member() -> tuple[Any | None, str, bool]:
                """The member's payload (`None` when `{}`), its shape
                ("empty", "keyless" or "keyed") and whether it holds `latest`."""
                payload = json.loads(self._facts_zip_read(bulk_path, f"CIK{cik}.json"))
                if not _keyless_member(payload):
                    return payload, "keyed", _holds_accession(payload, cik, latest)
                if "facts" not in payload:
                    return None, "empty", False
                payload = _identified(payload, cik)
                return payload, "keyless", _holds_accession(payload, cik, latest)

            read = self.validation_failures.collect(_FACTS_MEMBER, f"CIK{cik}.json", member)
            if read is None:
                return None, False, None
            bulk_payload, shape, holds = read
            if shape == "keyless":
                # #599: has facts despite missing `cik`; identified by the
                # zip member name it was read under.
                self.facts_bulk_keyless += 1
            elif shape == "empty":
                # #566: SEC's zip has `{}` members. As if absent from the
                # zip: the API is asked, never "no facts" assumed.
                self.facts_bulk_empty += 1
            if holds:
                return bulk_payload, True, _FACTS_MEMBER

        def ask() -> Any:
            try:
                return _answered(
                    edgar_raw.company_facts, cik, settings=self._settings, client=self._client
                )
            except httpx.HTTPStatusError as error:
                if error.response.status_code == 404:
                    return _NO_FACTS
                raise

        try:
            payload: Any = self._isolated(cik, ask, kind="cik", passthrough=_UNDECODABLE)
        except _UNDECODABLE as error:  # #578: a body that is not JSON; absent, nothing cached
            self.validation_failures.record(_FACTS_API, f"CIK{cik}.json", error)
            return None, False, None
        if payload is None:  # #3822: one CIK's 5xx or timeout: fenced, absent, nothing cached
            return None, False, None
        if payload is _NO_FACTS:
            absent = True
        else:
            absent = _empty_object(payload)
            if absent:
                self.facts_api_empty += 1  # #576: SEC's 200 `{}` is its 404
        if absent:
            if bulk_payload is not None:
                # The zip has this CIK's facts, only trailing `latest`: serve
                # them, marked incomplete so the next run asks again (#275).
                return bulk_payload, False, _FACTS_MEMBER
            self.facts_missing += 1
            return None, True, None  # no XBRL facts at all: an empty result is cached
        # #599: as above, identified by the API URL it was requested under.
        keyless = _keyless_member(payload) and "facts" in payload
        if keyless:
            payload = _identified(payload, cik)
        held = self.validation_failures.collect(
            _FACTS_API, f"CIK{cik}.json", partial(_holds_accession, payload, cik, latest)
        )
        if held is None:
            return None, False, None
        if keyless:
            self.facts_api_keyless += 1
        return payload, held, _FACTS_API


#: What fails an FSN period whole (#578): a parser refusal, or DuckDB failing
#: a member's read on a malformed line (#455, #498). DuckDB's I/O errors
#: still propagate.
_FSN_PARSE_ERRORS: tuple[type[Exception], ...] = (*PARSE_ERRORS, duckdb.InvalidInputException)

#: The validation collector's input names for company facts and per-CIK
#: submissions (#578 parts 2 and 3).
_FACTS_MEMBER = "companyfacts.zip member"
_FACTS_API = "companyfacts API"
_SUBMISSIONS_API = "submissions API"


class _HeaderMiss(enum.Enum):
    """Why `_header_acceptance` has no acceptance (#1494)."""

    UNREAD = "unread"
    OVERLONG = "overlong"
    NO_ACCEPTANCE = "no acceptance"
    FAILED = "failed"  # #3822: a 5xx or timeout past the retries; not an unread run


#: #1494: how many of a CIK's newest new stamps are tried, newest first, as the
#: anchor whose SGML header decides whether its submissions payload is trusted.
_SGML_ANCHORS = 3


#: What `response.json()` raises on a per-CIK API body that is not JSON
#: (#578 part 3): recorded like any other parse failure of that input.
def _answered(
    fetch: Callable[..., Any], *args: Any, _label: str | None = None, **kwargs: Any
) -> Any:
    """`fetch(...)`'s payload, refusing a JSON `null` (#3822 review): `None` is
    `_isolated`'s "this item failed", so a null answer is recorded as one
    item's failure (a `ValueError`) instead of passing as a missing input.
    `_label` names the fetch in that message when `fetch` is a wrapper (#3931)."""
    payload = fetch(*args, **kwargs)
    if payload is None:
        label = _label or getattr(fetch, "__name__", "fetch")
        raise ValueError(f"{label}: answer is JSON null")
    return payload


#: `_company_facts_payload`: the per-CIK API answered 404 (no XBRL facts).
_NO_FACTS = object()
_UNDECODABLE: tuple[type[Exception], ...] = (json.JSONDecodeError, UnicodeDecodeError)
#: `_fetch_submissions`'s marker for a recorded undecodable body.
_NOT_JSON = object()


def _message_hash(message: str) -> str:
    """The `failed_filings.json` key `accepted` is bound to (with the error
    class): the SHA-256 of the raw, unredacted message."""
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


def _same_value(a_source: str, a: float, b_source: str, b: float) -> bool:
    """Two sources' values for one key and date agree: exactly, or, when one
    side is FSN, within half a unit of FSN's 4th decimal place (#610 X1:
    105.1597 from FSN agrees with company facts' 105.159666). A NaN or an
    infinity never agrees (#629)."""
    if not (math.isfinite(a) and math.isfinite(b)):
        # #629: a NaN or an infinity never agrees, so the key is withheld;
        # `Decimal` would raise `InvalidOperation` and fail the whole source.
        return False
    if "fsn" not in (a_source, b_source):
        return a == b
    return abs(Decimal(repr(a)) - Decimal(repr(b))) <= _FSN_HALF_UNIT


def _empty_object(payload: Any) -> bool:
    """Whether a per-CIK API payload is an empty JSON object (#576: SEC
    answers 200 `{}` for some CIKs)."""
    return isinstance(payload, dict) and not payload


def _keyless_member(payload: Any) -> bool:
    """Whether a bulk zip's `CIK##########.json` member, or a per-CIK API
    payload, is an object with no `cik` (SEC ships empty `{}` members, #566,
    and a handful of non-empty payloads that carry `facts` but no `cik`,
    #599). Anything that is not an object is left to fail downstream; the
    caller tells the two keyless shapes apart by `"facts" in payload`."""
    return isinstance(payload, dict) and "cik" not in payload


def _identified(payload: Mapping[str, Any], cik: str) -> dict[str, Any]:
    """`payload` with its requested CIK substituted for `cik` (#599): when SEC
    omits `cik` from a payload that otherwise carries `facts`, the zip member
    name or API URL it was requested under is its only identity. Downstream
    readers (`_holds_accession`, `parse_company_facts`) then index
    `payload["cik"]` as usual, so the facts parsed from it carry `cik`."""
    return {**payload, "cik": cik}


def _holds_accession(payload: Any, cik: str, accession: str) -> bool:
    """Whether the company-facts `payload` (checked to be `cik`'s) carries any
    entry, of any concept, for `accession`."""
    if str(payload["cik"]).zfill(10) != cik:
        raise ValueError(f"company facts for CIK {payload['cik']!r} served for {cik}")
    try:
        return any(
            entry["accn"] == accession
            for concepts in payload["facts"].values()
            for concept in concepts.values()
            for entries in concept["units"].values()
            for entry in entries
        )
    except AttributeError as error:  # a list or string where an object belongs (#578)
        raise ValueError(f"company facts: malformed: {error!r}") from error


def _facts_key(latest: str, wanted: set[str]) -> str:
    """The facts cache key: the latest cover-form accession and the names
    asked for, so a new filing or a new name re-fetches."""
    return f"{latest}|{','.join(sorted(wanted))}"


@dataclass(frozen=True, slots=True)
class _FilenameExtract:
    """What one accession's filename fetch kept (T184b): `name` is a 10-K or
    cover filing's instance prefix, or a Form 25's exhibit ticker (`None`
    when its listing names none), and `pairs` the 10-K's Section 12(b)
    `(class title, exchange)` pairs. Never a document."""

    name: str | None
    pairs: tuple[tuple[str, str], ...]
    #: Whether the primary document was read for this entry. A cover filing's
    #: entry (prefix only) is not a 10-K's: if the same accession is later
    #: asked as a 10-K with an instance, the entry is a miss.
    document_read: bool = False


@dataclass
class _FilenameCounts:
    read: int = 0
    no_instance: int = 0
    no_exchange: int = 0
    form25_read: int = 0
    form25_no_exhibit: int = 0
    form25_uncached: int = 0
    fsn_no_symbol_only: int = 0
    fsn_missing: int = 0


_HEADING_12B_BYTES = re.compile(rb"section\s*12\s*\(\s*b\s*\)", re.IGNORECASE)
_TABLE_CLOSE_BYTES = re.compile(rb"</\s*table", re.IGNORECASE)


def _filename_cache_hit(
    cache: Mapping[str, _FilenameExtract], record: SubmissionRecord, read_document: bool
) -> _FilenameExtract | None:
    """`record`'s cached extract when it answers this ask: any entry when no
    document is read, else one with no instance or with its document read."""
    cached = cache.get(record.accession)
    if cached is not None and (not read_document or cached.name is None or cached.document_read):
        return cached
    return None


class _FetchDeferred(Exception):
    """A pool worker's fetch not sent: SEC's rate-limit block was set (#2932)."""


def _prefetch_reusable(future: Future[Any]) -> bool:
    """Whether a prefetched fetch's outcome is the one a sequential ask would
    get (#2932). Waits for the future. Every outcome is, but a cancelled or
    deferred one (nothing sent) and a `403`/`429` raised by `edgar_raw`'s
    rate-limit block: under concurrency a request can raise it at once
    because another thread's wait set the shared block flag, where the
    sequential fetch would have waited it out; those are asked again in
    order."""
    if future.cancelled():
        return False
    return _error_reusable(future.exception())


def _error_reusable(error: BaseException | None) -> bool:
    """`_prefetch_reusable`'s rule for a fetch's raised `error` (`None`: none)."""
    if isinstance(error, _FetchDeferred):
        return False
    return not (
        isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (403, 429)
    )


#: #3931: a worker that sent no request for a prefetch slot (nothing certain to ask).
_NOT_PREFETCHED = object()


@dataclass(frozen=True)
class _HeaderPrefetch:
    """#3931: a worker's read of `cik`'s first anchor header: the accession it
    read, and the text or the error the read raised."""

    accession: str
    text: str
    error: BaseException | None


class _StampPrefetch:
    """#3931: the stamp path's raw fetches on at most `edgar.stamp_fetch_workers`
    threads, `stamp_fetch_workers * 4` planned CIKs ahead of the main thread.

    Each planned CIK gets two futures in `source._stamp_prefetch`: its
    submissions payload and its first anchor header (`_HeaderPrefetch`, or
    `_NOT_PREFETCHED`). A worker only fetches; the main thread takes each
    answer in order through `_prefetched_or` / `_prefetched_header`, inside
    the same `_isolated` wrappers, so every count, failure record, streak
    and cache write is the sequential path's. An empty plan starts no thread.
    Every request still goes through `edgar_raw`'s one process-wide limiter
    and its rate-limit block."""

    def __init__(
        self, source: EdgarFilingSource, plan: Sequence[tuple[str, frozenset[str] | None]]
    ) -> None:
        self._source = source
        self._plan = list(plan)
        self._position = {cik: i for i, (cik, _) in enumerate(self._plan)}
        self._launched = 0
        self._window = source._settings.edgar.stamp_fetch_workers * 4
        self._pool: ThreadPoolExecutor | None = None
        self._closed = False
        # Per launched CIK: set once the main thread is done with it, so a job
        # not yet sent sends nothing (its slots resolve to `_NOT_PREFETCHED`).
        self._skip: dict[str, threading.Event] = {}

    def reach(self, cik: str) -> None:
        """The main thread is at `cik`: keep the next planned CIKs in flight."""
        position = self._position.get(cik)
        if position is None or self._closed:
            return
        target = min(len(self._plan), position + self._window)
        if target > self._launched:
            self._launch(self._plan[self._launched : target])
            self._launched = target

    def _launch(self, jobs: Sequence[tuple[str, frozenset[str] | None]]) -> None:
        source = self._source
        if self._pool is None:
            source._stamp_pool_open = True
            self._pool = ThreadPoolExecutor(
                max_workers=source._settings.edgar.stamp_fetch_workers,
                thread_name_prefix="edgar-stamp",
            )
        work = []
        for cik, anchors in jobs:
            submissions: Future[Any] = Future()
            header: Future[Any] = Future()
            source._stamp_prefetch[("submissions", cik)] = submissions
            source._stamp_prefetch[("header", cik)] = header
            skip = self._skip[cik] = threading.Event()
            work.append((contextvars.copy_context(), cik, anchors, submissions, header, skip))

        def run(
            job: tuple[
                contextvars.Context,
                str,
                frozenset[str] | None,
                Future[Any],
                Future[Any],
                threading.Event,
            ],
        ) -> None:
            context, cik, anchors, submissions, header, skip = job
            context.run(source._prefetch_stamp_job, cik, anchors, submissions, header, skip)

        # `map` queues every job now (the boundary test refuses `.submit`).
        self._pool.map(run, work)

    def done(self, cik: str) -> None:
        """`cik` is stamped: drop its prefetches the main thread did not take. A
        job not yet sent is told to send nothing; one still in flight (it may
        be waiting SEC's block out) is kept as an orphan every pool wait covers."""
        if (skip := self._skip.pop(cik, None)) is not None:
            skip.set()
        for key in (("submissions", cik), ("header", cik)):
            future = self._source._stamp_prefetch.pop(key, None)
            if future is None:
                continue
            if not future.done():
                self._source._stamp_orphans.append(future)
                continue
            if (
                not future.cancelled()
                and future.exception() is None
                and future.result() is not _NOT_PREFETCHED
            ):
                self._source.stamp_prefetch_unused += 1

    def close(self) -> None:
        """Stop the pool (queued jobs cancelled, running ones finished) and drop
        every slot left; safe to call twice."""
        if self._closed:
            return
        self._closed = True
        for skip in self._skip.values():
            skip.set()  # a job still queued sends nothing
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)
        self._source._stamp_pool_open = False
        self._source._stamp_orphans.clear()
        for cik, _ in self._plan[: self._launched]:
            for key in (("submissions", cik), ("header", cik)):
                self._source._stamp_prefetch.pop(key, None)


def _twelve_b_table_read(buffer: bytes) -> bool:
    """Whether `buffer` holds a Section 12(b) heading and a table closing
    after it: `cover_12b_exchanges` ends the block there, so no later byte
    can change its answer and the download stops."""
    heading = _HEADING_12B_BYTES.search(buffer)
    return heading is not None and _TABLE_CLOSE_BYTES.search(buffer, heading.end()) is not None


def _session_of(instant: datetime) -> date:
    """The New York day of `instant`, advanced to the next trading session
    (`store.master.session_of`, restated here as the calendar's two calls)."""
    day = instant.astimezone(_EASTERN).date()
    return day if is_session(day) else next_session(day)


def _common_line(pairs: Sequence[tuple[str, str]]) -> tuple[str | None, str | None]:
    """`(class title, exchange)` of the 12(b) line a row takes: the first
    plain common class (`store.master`'s test), else the table's only line
    when its title is blank; `(None, None)` otherwise, so a table of notes
    and preferreds names no exchange for the common stock."""
    for title, exchange in pairs:
        if _is_plain_common(title):
            return title, exchange
    if len(pairs) == 1 and not pairs[0][0].strip():
        return None, pairs[0][1]
    return None, None


def _dei_symbol(
    prefix: str, filing: FsnFiling | None, symbol_only: Sequence[str] | None
) -> str | None:
    """The filing's own `dei:TradingSymbol` for the confirmation rule: the
    tag equal to `prefix` when it has one, else the first tag sorted; `None`
    when it has none, and when its FSN entry never recorded the symbol-only
    field (`symbol_only` is `None`; counted by the caller, never read as "no
    tag")."""
    if filing is None or symbol_only is None:
        return None
    tags = sorted({*symbol_only, *(item.ticker for item in filing.listings)})
    if not tags:
        return None
    for tag in tags:
        if tag.strip().upper() == prefix.strip().upper():
            return tag
    return tags[0]


_CIK_PATTERN = re.compile(r"\d{10}")


def _validate_cik(cik: str) -> None:
    if not isinstance(cik, str) or not _CIK_PATTERN.fullmatch(cik):
        raise ValueError(f"cik must be a 10-digit zero-padded string, got {cik!r}")


@dataclass
class _StoredReads:
    """One binding's table reads (#2920): each is one scan, made on first use
    and dropped by `use_index`, so a new or rebound index reads afresh."""

    first_rows: dict[str, list[stored_index.FilingRow]] = field(default_factory=dict)
    loaded: set[str] = field(default_factory=set)
    issuers: frozenset[str] | None = None
    pending: tuple[UnstampedFiling, ...] | None = None
    accession_ciks: dict[str, frozenset[str]] | None = None
    new_by_cik: dict[str, list[stored_index.FilingRow | stored_index.Listing]] | None = None


def _is_html_document(name: str) -> bool:
    """Whether a `primaryDocument` is an HTML file (`form25.htm`), the
    document an issuer's own Form 25 is filed as (#3084)."""
    return name.lower().endswith((".htm", ".html"))


def _filed_by(row: AccessionRow) -> bool:
    """Whether `row` is listed under the CIK that submitted it (the accession prefix)."""
    return int(row.accession[:10]) == int(row.cik)


class _EveryAccession(dict[str, datetime]):
    """An `acceptance` mapping that stamps every company-facts entry with a
    placeholder, so `parse_company_facts` yields every entry for caching;
    the real stamp is applied at read time from `_load_stamps`."""

    _PLACEHOLDER = datetime(2000, 1, 1, tzinfo=UTC)

    def get(self, key: str, default: datetime | None = None) -> datetime:  # type: ignore[override]
        return self._PLACEHOLDER


_FactsCache = list[tuple[str, str, date, float]]


def _cached_latest(path: Path, cik: str) -> str | None:
    """The latest cover-form accession a facts cache file was keyed by, or
    None when there is no usable cache (the bulk decision's staleness probe,
    which cannot know the names a later `facts` call will ask for)."""
    key = _cached_key(path, cik, PARSER_VERSION)
    return None if key is None else key.split("|", 1)[0]


def _cached_key(path: Path, cik: str, version: int) -> str | None:
    """The key a per-CIK cache file was written under, or None when there is
    no usable file (absent, truncated, another version or CIK).

    #3032: read from the file's key sidecar (`_key_sidecar_path`) when the
    sidecar still describes the file on disk (same size, mtime and inode),
    else from a full parse (`_parse_cache_key`), which then writes the
    sidecar so the next run skips the parse. Fail-closed: a sidecar that is
    absent, unreadable, for another version or CIK, or describing another
    file (a truncated, rewritten or restored one) is ignored."""
    try:
        before = path.stat()
    except OSError:
        return None
    sidecar = _read_key_sidecar(path, cik, version, before)
    if sidecar is not None:
        return sidecar
    key = _parse_cache_key(path, cik, version)
    if key is not None:
        with contextlib.suppress(OSError):
            if _stat_identity(path.stat()) == _stat_identity(before):  # unchanged mid-parse
                _write_key_sidecar(path, cik, version, key, before)
    return key


def _parse_cache_key(path: Path, cik: str, version: int) -> str | None:
    """`_cached_key` by a full parse of the cache file: the reference answer
    a key sidecar must agree with."""
    try:
        data = json.loads(path.read_bytes())
        if data["version"] != version or data["cik"] != cik:
            return None
        return str(data["key"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _key_sidecar_path(path: Path) -> Path:
    """`<cik>.json.key` beside the cache file `<cik>.json` (#3032)."""
    return path.with_name(f"{path.name}.key")


def _stat_identity(st: os.stat_result) -> tuple[int, int, int]:
    """What a key sidecar pins of its cache file: size, mtime (ns) and inode.
    `write_atomic` replaces the file, so every rewrite changes the inode."""
    return (st.st_size, st.st_mtime_ns, st.st_ino)


def _read_key_sidecar(path: Path, cik: str, version: int, st: os.stat_result) -> str | None:
    """The key `path`'s sidecar records, or None unless the sidecar is
    well formed, names `version` and `cik`, and pins exactly `st`."""
    try:
        data = json.loads(_key_sidecar_path(path).read_bytes())
        if (
            data["version"] != version
            or data["cik"] != cik
            or [data["size"], data["mtime_ns"], data["ino"]] != list(_stat_identity(st))
            or not isinstance(data["key"], str)
        ):
            return None
        return data["key"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_key_sidecar(path: Path, cik: str, version: int, key: str, st: os.stat_result) -> None:
    """Record `key` for the cache file `path` as `st` describes it."""
    size, mtime_ns, ino = _stat_identity(st)
    data = {
        "version": version,
        "cik": cik,
        "key": key,
        "size": size,
        "mtime_ns": mtime_ns,
        "ino": ino,
    }
    edgar_raw.write_atomic(_key_sidecar_path(path), json.dumps(data).encode("utf-8"))


def _write_keyed_cache(path: Path, data: Mapping[str, Any]) -> None:
    """Write a per-CIK cache file (`version`, `cik`, `key`, ...) and then its
    key sidecar (#3032). A crash between the two leaves the old sidecar,
    which pins the old file, so the next read falls back to a full parse."""
    body = json.dumps(data).encode("utf-8")
    edgar_raw.write_atomic(path, body)
    st = path.stat()
    if st.st_size == len(body):  # else another writer replaced it: no sidecar
        _write_key_sidecar(path, str(data["cik"]), int(data["version"]), str(data["key"]), st)


def _carries_a_tag(payload: Mapping[str, Any], tags: Mapping[str, Sequence[str]]) -> bool:
    """Whether the payload carries any configured `taxonomy:tag` at all
    (`statement_none` counts the CIKs that carry none)."""
    facts = payload["facts"]
    return any(
        tag.partition(":")[2] in facts.get(tag.partition(":")[0], {})
        for fallbacks in tags.values()
        for tag in fallbacks
    )


def _without_accessions(
    payload: Mapping[str, Any],
    tags: Mapping[str, Sequence[str]],
    drop: Callable[[str], bool],
) -> dict[str, Any]:
    """`payload` cut to the configured tags with the entries of every
    accession `drop` names removed (#1060: the parse counts skip what the
    read filters drop). Entries are shared, not copied."""
    facts: Mapping[str, Any] = payload["facts"]
    kept: dict[str, dict[str, Any]] = {}
    for fallbacks in tags.values():
        for tag in fallbacks:
            taxonomy, _, local = tag.partition(":")
            concept = facts.get(taxonomy, {}).get(local)
            if concept is None or local in kept.get(taxonomy, {}):
                continue
            units = {
                unit: [e for e in entries if not drop(e["accn"])]
                for unit, entries in concept["units"].items()
            }
            kept.setdefault(taxonomy, {})[local] = {**concept, "units": units}
    return {**payload, "facts": kept}


def _reached(
    payload: Any | None, stamps: Mapping[str, SubmissionRecord], cover_forms: Sequence[str]
) -> str:
    """The latest stamped cover-form accession a trailing payload holds, or
    `""`: the key a trailing member's statement cache is written under."""
    if payload is None:
        return ""
    held = {
        entry["accn"]
        for concepts in payload["facts"].values()
        for concept in concepts.values()
        for entries in concept["units"].values()
        for entry in entries
    }
    bases = set(cover_forms)
    candidates = [
        r
        for r in stamps.values()
        if r.accession in held and r.accepted_at is not None and r.form.removesuffix("/A") in bases
    ]
    if not candidates:
        return ""
    return max(candidates, key=lambda r: (r.accepted_at, r.accession)).accession


def _statement_record_to_json(record: StatementFactRecord) -> list[object]:
    """An unstamped cached entry: its form, stamp and `comparative` are
    the read's (module docstring "Statement facts")."""
    start = None if record.period_start is None else record.period_start.isoformat()
    return [
        record.fact_name,
        record.xbrl_tag,
        start,
        record.period_end.isoformat(),
        record.value,
        record.unit,
        record.accession,
        record.filed.isoformat(),
    ]


def _statement_conflict_to_json(conflict: StatementConflict) -> list[object]:
    start = None if conflict.period_start is None else conflict.period_start.isoformat()
    return [
        conflict.accession,
        conflict.fact_name,
        start,
        conflict.period_end.isoformat(),
        list(conflict.values),
    ]


def _optional_date(value: object) -> date | None:
    return None if value is None else date.fromisoformat(str(value))


def _load_statement_cache(path: Path, cik: str, key: str) -> StatementFactsParse | None:
    """The cached unstamped entries and conflicts, or None when the file is
    unusable or keyed otherwise."""
    try:
        data = json.loads(path.read_bytes())
        if data["version"] != STATEMENT_VERSION or data["cik"] != cik or data["key"] != key:
            return None
        records = tuple(
            StatementFactRecord(
                cik=cik,
                fact_name=str(name),
                xbrl_tag=str(tag),
                period_start=_optional_date(start),
                period_end=date.fromisoformat(str(end)),
                value=float(value),
                unit=str(unit),
                form="",
                accession=str(accession),
                accepted_at=None,
                filed=date.fromisoformat(str(filed)),
                comparative=False,
            )
            for name, tag, start, end, value, unit, accession, filed in data["records"]
        )
        conflicts = tuple(
            StatementConflict(
                str(accession),
                str(name),
                _optional_date(start),
                date.fromisoformat(str(end)),
                tuple(float(v) for v in values),
            )
            for accession, name, start, end, values in data["conflicts"]
        )
        return StatementFactsParse(records, conflicts, 0, 0)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _load_facts_cache(path: Path, cik: str, key: str) -> _FactsCache | None:
    try:
        data = json.loads(path.read_bytes())
        if data["version"] != PARSER_VERSION or data["cik"] != cik or data["key"] != key:
            return None
        return [
            (str(name), str(accession), date.fromisoformat(str(as_of)), float(value))
            for name, accession, as_of, value in data["facts"]
        ]
    except (OSError, ValueError, KeyError, TypeError):
        return None  # absent, truncated, another version or a new latest accession


def _strip(facts: Sequence[FactRecord]) -> tuple[_CachedFact, ...]:
    return tuple(_fact_from_json(_fact_to_json(f)) for f in facts)


@dataclass(frozen=True, slots=True)
class _CachedFact:
    """One cached cover-page share fact, unstamped (T11e re-stamps it, as
    an FSN share is, never from this cache)."""

    fact_name: str
    as_of_date: date
    class_member: str
    value: float


@dataclass(frozen=True, slots=True)
class _CachedCoverPage:
    """A per-document cover-page parse cached under `COVER_VERSION`, its
    stamp stripped (T11d re-stamps from `_load_stamps` at read time).
    `entity_cik` is the CIK the cover page names."""

    entity_cik: str
    listings: tuple[CoverListing, ...]
    facts: tuple[_CachedFact, ...]


@dataclass(frozen=True, slots=True)
class _CachedHeader:
    """A per-document SGML-header SIC cached under `HEADER_VERSION`. `sic`
    itself may legitimately be `None`; the cache file's absence (not this
    type) means "fetch it"."""

    sic: int | None


@dataclass(frozen=True, slots=True)
class _CachedDelisting:
    """A per-document `parse_delisting` result cached under
    `DELISTING_VERSION`, its stamp stripped (re-applied from `_stamp` at
    read time, as cover pages and headers are)."""

    cik: str
    form: str
    class_title: str
    exchange: str
    effective_on: date | None


def _fact_to_json(fact: FactRecord) -> list[object]:
    return [fact.fact_name, fact.as_of_date.isoformat(), fact.class_member, fact.value]


def _fact_from_json(item: Sequence[object]) -> _CachedFact:
    fact_name, as_of_date, class_member, value = item
    return _CachedFact(
        fact_name=str(fact_name),
        as_of_date=date.fromisoformat(str(as_of_date)),
        class_member=str(class_member),
        value=float(value),  # type: ignore[arg-type]
    )


def _fsn_period_start(period: str) -> date:
    """The first calendar day of an FSN period spelled `YYYYqN` or `YYYY_MM`
    (a quarter's first month)."""
    if "q" in period:
        year, qtr = period.split("q")
        return date(int(year), (int(qtr) - 1) * 3 + 1, 1)
    year, month = period.split("_")
    return date(int(year), int(month), 1)


def _fsn_period_sort_key(period: str) -> tuple[int, int, int]:
    """As `edgar_raw._fsn_period_sort_key`: a quarter ranks ahead of the
    months it may later split into, at the same first month."""
    start = _fsn_period_start(period)
    return (start.year, start.month, 0 if "q" in period else 1)


# --- FSN data sets: zip extraction and DuckDB reads (T11c) ------------------


def _fsn_extract(zip_path: Path, extract_dir: Path) -> dict[str, Path]:
    """Extract `sub.tsv`, `num.tsv`, `txt.tsv` and `dim.tsv` from `zip_path`
    into `extract_dir`; raises `ValueError` if the zip is missing one."""
    with zipfile.ZipFile(zip_path) as archive:
        names = {name.lower(): name for name in archive.namelist()}
        paths: dict[str, Path] = {}
        for member in _FSN_MEMBERS:
            real_name = names.get(member)
            if real_name is None:
                raise ValueError(f"FSN zip {zip_path.name} is missing {member}")
            paths[member] = Path(archive.extract(real_name, path=extract_dir))
    return paths


def _fsn_rows(
    path: Path,
    columns: Sequence[str],
    *,
    where: str | None = None,
    params: Sequence[object] = (),
    free_text: str | None = None,
) -> list[dict[str, str]]:
    """`columns` of `path` (a tab-separated FSN member) as plain string
    dicts, via DuckDB `read_csv` with every column read as `varchar` (FSN's
    own convention: numeric-looking columns like `cik` can have leading
    zeros truncated otherwise) and no quoting (FSN's fields are never
    quoted, and a bare `"` inside a `txt.tsv` value must not start one).
    A zero-byte member (no header row at all -- a real FSN file never is
    one, but a test fixture may be) has no columns to select and yields no
    rows rather than a DuckDB binder error.

    DuckDB fails the whole read on one malformed line, so the member is
    first rewritten in place by `_fsn_normalize_member` (#455, #498);
    `free_text` names the member's free-text column whose literal tabs may
    be folded (`txt.tsv`'s `value`, `dim.tsv`'s `segments`), and is `None`
    for every other member, whose surplus tabs still fail the read."""
    if path.stat().st_size == 0:
        return []
    _fsn_normalize_member(path, free_text=free_text)
    column_list = ", ".join(columns)
    sql = (
        f"SELECT {column_list} FROM read_csv(?, delim='\t', header=true, "
        "all_varchar=true, quote='')"
    )
    if where:
        sql += f" WHERE {where}"
    connection = duckdb.connect()
    try:
        cursor = connection.execute(sql, [str(path), *params])
        names = [description[0] for description in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
    finally:
        connection.close()


def _fsn_normalize_member(path: Path, *, free_text: str | None = None) -> None:
    """Rewrite `path`, streamed (an FSN member reaches hundreds of MB), so
    DuckDB can read it; anything else is kept byte for byte.

    - An invalid UTF-8 byte becomes U+FFFD (FSN members are not always valid
      UTF-8; #455).
    - With `free_text` (which must name a header column), a line with more
      fields than the header keeps its surplus in that column, each surplus
      tab replaced by U+FFFD: a 2015 `txt.tsv` note carries unquoted tabs in
      `value`, its last column, and a 2025 `dim.tsv` InvestmentIdentifier
      in `segments`, its middle one (#498). The U+FFFD makes `parse_fsn`
      fail an accession whose kept listing value or class member had one.
      A line with fewer fields, or any surplus without `free_text`, is left
      for DuckDB to fail loudly: folding a column that is not free text
      would shift fields silently.
    """
    cleaned = path.with_name(path.name + ".normalized")
    with (
        path.open(encoding="utf-8", errors="replace", newline="") as source,
        cleaned.open("w", encoding="utf-8", newline="") as target,
    ):
        header = source.readline()
        target.write(header)
        names = header.rstrip("\r\n").split("\t")
        if free_text is not None and free_text not in names:
            raise ValueError(f"{path.name}: no {free_text!r} column to fold tabs into")
        column = names.index(free_text) if free_text is not None else -1
        tabs = len(names) - 1
        for line in source:
            if column >= 0 and line.count("\t") > tabs:
                body = line.rstrip("\r\n")
                fields = body.split("\t")
                surplus = len(fields) - len(names)
                folded = "\ufffd".join(fields[column : column + surplus + 1])
                fields[column : column + surplus + 1] = [folded]
                line = "\t".join(fields) + line[len(body) :]
            target.write(line)
    cleaned.replace(path)


def _fsn_validators_dict(headers: httpx.Headers) -> dict[str, str | None]:
    """The subset of `headers` a period's manifest compares run to run."""
    return {
        "last_modified": headers.get("Last-Modified"),
        "etag": headers.get("ETag"),
        "content_length": headers.get("Content-Length"),
    }


def _usable_validators(validators: Mapping[str, str | None]) -> bool:
    """An `ETag` or `Last-Modified`: `Content-Length` alone cannot tell a
    re-issue of the same size from the original."""
    return bool(validators.get("etag") or validators.get("last_modified"))


def _fsn_filing_to_json(filing: FsnFiling) -> dict[str, Any]:
    return {
        "form": filing.form,
        "sic": filing.sic,
        "listings": [[item.title, item.ticker, item.exchange] for item in filing.listings],
        "shares": [[s.class_member, s.value, s.as_of_date.isoformat()] for s in filing.shares],
        # #1624: a `dei:TradingSymbol` that names no exchange, T184's reading
        # of the filing. Without it a cached filing loses the tag, and a
        # filename reading that asked for it would find none.
        "symbol_only": list(filing.symbol_only),
    }


def _fsn_symbol_only(data: Mapping[str, Any]) -> tuple[str, ...]:
    """The symbol-only tags one cached FSN entry records (#1624).

    A missing key is an entry written before #1624, which recorded none.
    Anything else must be the list of strings the writer wrote: a cache file
    is a file on disk, so a corrupt or hand-edited one that holds a string, a
    dict or a list of something else is refused rather than read as the
    letters of one symbol or as symbols that are not strings."""
    recorded = data.get("symbol_only")
    if recorded is None:
        return ()
    if not isinstance(recorded, list) or not all(isinstance(item, str) for item in recorded):
        raise TypeError(
            f"cached symbol_only must be a list of strings, got {type(recorded).__name__}"
        )
    return tuple(recorded)


def _fsn_filing_from_json(accession: str, cik: str, data: Mapping[str, Any]) -> FsnFiling:
    return FsnFiling(
        accession=accession,
        cik=cik,
        form=data["form"],
        sic=data["sic"],
        listings=tuple(CoverListing(*listing) for listing in data["listings"]),
        shares=tuple(
            FsnShare(member, value, date.fromisoformat(as_of))
            for member, value, as_of in data["shares"]
        ),
        # An entry written before #1624 has no tag recorded (the field is
        # T184's, and the cache kept only what its parser wrote). Reading it
        # as none is right only for a cache nobody has asked the tag of: the
        # release-time re-extraction (T184h's `FSN_VERSION` bump) rewrites
        # every entry with the tag its filing carries. No bump here, because
        # every reading this cache already served is unchanged by the field.
        symbol_only=_fsn_symbol_only(data),
    )


# --- the ownership-forms census (T307b, #2435) ---------------------------------
#
# A read-only walk of the full-history quarterly `form.idx` that counts, with no
# store and no `securities` filter (every filer), how many accessions of the
# ownership event forms were filed each year and what fetching them would cost at
# the EDGAR rate limit. It writes nothing: no store, no cache, no file. T307 (the
# fetch and ingest) shares only the module, not these functions.
#
# The form column in `form.idx` is nominally 12 characters (up to the header's
# "Company Name"), but real rows pad it to 17 characters. `census_quarter`
# extracts the form by trying, in order: (1) the text before the first run of
# two or more spaces; (2) the header's "Company Name" offset; (3) a prefix match
# against the wanted forms list.
# If a wanted form is identified but the tail (CIK, date, accession) does not
# parse, or the filing date is invalid (e.g., 2016-99-99), the row is counted
# in `unparsed_rows` and not silently dropped.

#: The six forms of the #2435 amendment, as the filing index names them. The
#: `events.sec_forms` key (T305) takes over once it exists; the census takes the
#: list as a parameter.
CENSUS_FORMS: tuple[str, ...] = (
    "SC 13D",
    "SC 13D/A",
    "SCHEDULE 13D",
    "SCHEDULE 13D/A",
    "4",
    "4/A",
)
#: Forms whose facts come from one XML document per accession (structured 13D since
#: 2024-12, and Form 4). The unstructured `SC 13D` is read from the SGML header
#: (`edgar.header_bytes`), a separate request kind the census counts apart.
CENSUS_XML_FORMS: frozenset[str] = frozenset({"SCHEDULE 13D", "SCHEDULE 13D/A", "4", "4/A"})
#: The first year of EDGAR's full-index.
CENSUS_FIRST_YEAR = 1993
#: An assumed size of one filing XML. The index cannot say; the census prints it as
#: an assumption, and the `ingest` option overrides it.
CENSUS_XML_BYTES_ASSUMED = 20_000

_CENSUS_FORM_COLUMN = re.compile(r"\s{2,}")
_CENSUS_NAME_HEADER = re.compile(r"^Form Type\s+Company Name")
# What follows the form column: the name (any text, may be blank), the CIK, the date
# filed and the file name. The form is never read from this tail.
_CENSUS_TAIL = re.compile(
    r"^(?:.*\s)?(?P<cik>\d+)\s+(?P<filed>\d{4}-\d{2}-\d{2})\s+"
    r"edgar/data/\d+/(?P<accession>\d{10}-\d{2}-\d{6})\.txt\s*$"
)


@dataclass(frozen=True)
class FormsYear:
    """One filing year of the census: distinct accessions per form (a joint filing
    is listed once per filer in the index, counted once here), the requests the
    ownership read would make and the distinct index CIKs (every filer)."""

    year: int
    accessions: Mapping[str, int]
    xml_requests: int
    header_requests: int
    ciks: int


@dataclass(frozen=True)
class FormsCensus:
    """The census of a full-index walk. `unparsed_rows` counts rows of the wanted
    forms that did not parse (counted, never silently dropped)."""

    years: tuple[FormsYear, ...]
    index_requests: int
    index_bytes: int
    unparsed_rows: int


def census_quarter(
    text: str, forms: Sequence[str] = CENSUS_FORMS
) -> tuple[dict[int, dict[str, set[str]]], dict[int, set[str]], int]:
    """Per filing year, the accessions of each wanted form and the index CIKs in one
    quarter's `form.idx` text, plus the count of wanted rows that did not parse.

    Pure: every filer counts, none is filtered against any master. An accession is
    one XML or header request however many filers the index lists it under.
    """
    wanted = frozenset(forms)
    accessions: dict[int, dict[str, set[str]]] = {}
    ciks: dict[int, set[str]] = {}
    unparsed = 0
    name_at: int | None = None  # the header's `Company Name` offset: the form column's end
    for line in text.splitlines():
        if _CENSUS_NAME_HEADER.match(line):
            name_at = line.index("Company Name")
            continue
        if "edgar/data/" not in line:
            continue
        # The form column ends at the header's `Company Name` offset, but real rows pad it
        # wider than the header (17 vs 12), so the offset alone cuts `SCHEDULE 13D/A`. Take
        # the text before the first run of two spaces when that is a wanted form, else the
        # offset slice (a name one space from a short form: `SC 13D` is not a split point).
        form = _CENSUS_FORM_COLUMN.split(line, maxsplit=1)[0].strip()
        if form not in wanted and name_at is not None:
            form = line[:name_at].strip()
            # Never truncate a longer form name (`SCHEDULE 13D/A` cut to `SCHEDULE 13D`):
            # a form ends at a space or the line's end.
            if line[len(form) : len(form) + 1].strip():
                form = ""
        # Fallback: try to match a wanted form as a prefix of the line (handles one-space
        # rows where the form is not padded to 17 chars and there's only one space before
        # the name). Check wanted forms sorted by length descending to match longest first.
        if form not in wanted:
            for w in sorted(wanted, key=len, reverse=True):
                if line.startswith(w) and (len(line) == len(w) or line[len(w)] == " "):
                    form = w
                    break
        if form not in wanted:
            continue
        tail_start = len(form)
        match = _CENSUS_TAIL.match(line[tail_start:])
        if match is None:
            unparsed += 1
            continue
        # Validate the filing date; reject invalid dates like 2016-99-99.
        try:
            filed_date = date.fromisoformat(match["filed"])
        except ValueError:
            unparsed += 1
            continue
        year = filed_date.year
        accessions.setdefault(year, {}).setdefault(form, set()).add(match["accession"])
        ciks.setdefault(year, set()).add(f"{int(match['cik']):010d}")
    return accessions, ciks, unparsed


def census_filing_index(
    fetch: Callable[[int, int], str],
    *,
    through: tuple[int, int],
    first_year: int = CENSUS_FIRST_YEAR,
    forms: Sequence[str] = CENSUS_FORMS,
    xml_forms: frozenset[str] = CENSUS_XML_FORMS,
) -> FormsCensus:
    """Walk every `(year, quarter)` from `first_year` QTR1 through `through` with
    `fetch` (the raw `form.idx` text; it is the only I/O) and count the wanted forms.

    Reads and writes nothing else. Index CIKs are distinct per year across quarters.
    """
    last_year, last_qtr = through
    totals: dict[int, dict[str, int]] = {}
    cik_sets: dict[int, set[str]] = {}
    requests = 0
    size = 0
    unparsed = 0
    for year in range(first_year, last_year + 1):
        for qtr in range(1, 5):
            if (year, qtr) > (last_year, last_qtr):
                break
            text = fetch(year, qtr)
            requests += 1
            size += len(text.encode("utf-8"))
            per_year, per_cik, bad = census_quarter(text, forms)
            unparsed += bad
            for y, by_form in per_year.items():
                counts = totals.setdefault(y, {})
                for form, accs in by_form.items():
                    counts[form] = counts.get(form, 0) + len(accs)
            for y, found in per_cik.items():
                cik_sets.setdefault(y, set()).update(found)
    years = tuple(
        FormsYear(
            year=y,
            accessions=dict(sorted(counts.items())),
            xml_requests=sum(n for f, n in counts.items() if f in xml_forms),
            header_requests=sum(n for f, n in counts.items() if f not in xml_forms),
            ciks=len(cik_sets.get(y, ())),
        )
        for y, counts in sorted(totals.items())
    )
    return FormsCensus(years, requests, size, unparsed)
