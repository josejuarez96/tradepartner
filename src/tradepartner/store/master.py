"""Security master core (spec req 3): `securities` and `listings` rows from a
`FilingSource`, and `securities_as_of`.

`build_master` is pure (records in, rows out); `write_master` inserts them.
Delisting rows and their read-time derivation are T8b; classification is T9.

**Existence.** A CIK gets a `securities` row from its **earliest issuer
filing** in the full-history filing index (`master.issuer_forms`; a Form 4
reporting owner never qualifies), `known_at` = that acceptance, `name` = the
index's company name at that filing, `provenance = filing`. The index is
always read with no `since`, so delisted names exist at every historical T.

**One `security_id` per listed class** (see `store/schema.py`). The CIK's
first security is `primary_security_id(cik)` (the CIK itself). Cover pages
(`dei:Security12bTitle`, `TradingSymbol`, `SecurityExchangeName`) are walked
in acceptance order; each listed class matches an existing class by its
title up to the first comma (so a reworded par-value clause is the same
class), else by a ticker it currently trades under, and no class takes two
items of one page unless it is the same ticker on a second exchange. Title
first means two classes that swap tickers keep their own ids. The primary
is the first common-equity class (`_COMMON_WORDS`) on the earliest cover
page, else its first class; any later unmatched class becomes
`<cik>:<title-slug>`, with a `securities` row known at the cover page that
first names it. A class whose ticker and title both change on one cover
page is read as a new class: a documented limit, not a guess.

**Listings.** A `filing` listing row is written when a class shows a
(ticker, exchange) pair it did not show on its previous cover page, so a
ticker change or an exchange transfer adds a row and a repeated cover page
does not. `valid_from` is the XNYS session on or after the acceptance's
New York date; `known_at` is the acceptance. A class shows a pair once per
page: when a page lists one class's pair under two titles (a filer's
duplicate, e.g. an ADS and its underlying shares, or two notes given one
ticker), the row takes the first item's title.

**Relistings** (#820, spec req 4). A Form 25 (`source.delistings()`, any
of `DELISTING_FORMS`) is matched to a class known before it, as
`store.delistings` resolves it (`_form25_classes`): the one class listed
on its exchange whose title matches up to the first comma, else, for a
plain common-equity title, the one plain-common class on that exchange; a
title naming several classes ("Common stock and warrants", #1163) is
matched through the common classes it names. The next cover page
accepted after it that lists that class on that exchange opens a new row
even for an unchanged pair (a holding-company reorganisation, a change of
domicile, an LP or REIT conversion: CMPR, CG, WELL, FCFS, KIM), with
`known_at` that cover page's acceptance and `valid_from` no earlier than
the session after the filing session. A cover page before the delisting
takes effect (the effective day: the filing's, else filing day + 10) only
shows shares still trading and relists nothing (a Form 25 ends the latest listing
starting on or before that session). An amendment (`/A`) does not re-arm
a class and exchange that already had one, so a late 25-NSE/A never
splits the listing it amends. A cover page that shows the class only on
another exchange (and not on the Form 25's) settles it as a transfer: a later move back is
an ordinary new row, never a relisting.

**New equity after a Form 25 is a new security** (owner decision on
#820): when the CIK filed an 8-A12B (a new 12(b) registration) between
`master.transfer_window_sessions` sessions before the filing session and
that cover page, the relisted shares are a successor, not the old class:
post-bankruptcy equity (CRC, OAS, DBD, GPOR, MNK, WW, WOLF all filed one,
none of the five reorganisations above did). The successor gets the id
`<cik>@<valid_from>`, its own `securities` row known at the cover page,
the old class's titles, and a row starting no earlier than the session
after the Form 25's effective day (that cover page may precede it).
The old class takes no later cover-page item, so no listing joins the two
and no return spans the gap. A Form 15 (15-12B or 15-12G) within
`master.reorganisation_window_sessions` sessions of the Form 25 vetoes
it: the old class was exchanged in a reorganisation or merger, so the
8-A12B registers the same holders' shares (WSC's merger, #834; every
reorganisation above filed one, no bankruptcy did). `MasterBuild.successions` records each pair.
New equity listed only on **another exchange** than the Form 25's
(#3056, GPOR: 25-NSE on NASDAQ, 8-A12B at emergence three months after
it took effect, the next cover page on NYSE) is a successor too when the
8-A12B was accepted from the session after the delisting took effect,
with the same Form 15 veto. An exchange transfer registers its new
exchange before the old listing ends, so its earlier 8-A12B never
qualifies and the page still settles it as a transfer (CTO).
The id has no `<cik>:` prefix on purpose: the price resolver treats it as
its own company, so its listing takes the ticker from the old holder,
which has left by then. Limit: an 8-A12B for another class (new notes) in
that window also makes a successor; the error is a split history, never
a return across a bankruptcy.

**Listing evidence without a cover page** (#834). Two other records
relist a class a Form 25 left pending, for its last pairs on that
exchange, from the session after the Form 25 took effect: an 8-K12B (a
successor issuer's 12(b) registration under Rule 12g-3) accepted after
the class's last cover page, with no 8-A12B near the Form 25 (that
registers another exchange or new equity, which a cover page settles:
CTO's transfer), known at the later of it and the Form 25
(FRT, whose later cover pages parse with no listing; OKE before its next
cover page); else the earliest companies snapshot fetched after the Form
25 that still names the ticker on that exchange, `provenance =
snapshot`, known at the fetch (SA). The 8-K12B must fall inside
`master.reorganisation_window_sessions` sessions of the Form 25's filing
session (so an old Form 25 is never revived years later), and the fetch
must come `master.snapshot_relisting_lag_days` after the effective day
with no Form 15 from that window's start to the fetch (so a fetch before
SEC drops a delisted or acquired name's ticker never relists it). Fetches are judged in time
order with the cover pages, against what was known at the fetch. The same new-equity test applies. A
company acquired into another CIK (GORO, STRR) has neither, and stays
delisted: its ticker's later bars belong to the other CIK.

**Snapshot listings** (pre-~2019 names have no cover page). A companies
snapshot entry attaches to the class trading under its ticker on the cover
pages known at its `fetched_at` (never later ones), or to the primary of a
CIK with no cover page yet and one ticker in that fetch; anything else is
returned in `unmatched_snapshot` rather than guessed. When
`master.static_columns` includes both `ticker` and `exchange`, the row is
`snapshot_static` and `valid_from` is the class's first session, but only
where no cover page covers that span and the class's earliest cover-page
listing has the snapshot's ticker and exchange (a changed ticker leaves the
earlier one unknown: reported, not written). Otherwise the row is
`snapshot`, valid from the fetch session, and only for a class with no
cover page. `known_at` is always the fetch time. Only the earliest fetch
writes a class's static span.

**Snapshot renames** (#2291, #2295). The SEC's ticker file is current-only and each
nightly run fetches it once. The store records every ticker sighting, including
ones that derive no listing. `build_master` judges the stored history and the
current fetch in time order. One new ticker sighting is pending; a second
matching fetch confirms a `snapshot` row valid from the first sighting's
session, known only at the second fetch. A return to the confirmed ticker
clears the pending sighting. A class with a cover page known at the
fetch, or a change on its latest span's own session, is reported in
`unmatched_snapshot` instead (once per ticker and exchange). An exchange
change alone writes nothing, in either mode (with `static_columns` off it
wrote a fresh `snapshot` row before #2291). `master-retract` builds without
the stored fetches, so it never derives a rename row: harmless while
`retraction.underived` judges only filing rows, and to revisit if it ever
judges snapshot rows. A name absent from today's fetch (delisted)
gets no row: its stored rows only re-derive themselves. A name delisted before the snapshot and
before cover pages has no listing at all: it is returned in
`unlisted_securities` so health and the survivorship gap can count it.

**Issue #35 is open.** Whether a `snapshot_static` row may be read before
its own `known_at` is an owner decision. This module writes the honest
`known_at` and `provenance`; `securities_as_of`, like T6's
`listings_as_of`, shows no row before its `known_at`.

**Benchmarks** (`benchmarks` config) are seeded, not derived from EDGAR:
`BENCH:<ticker>`, `benchmark = TRUE`, `source = config`, cik and name from
the snapshot entry with that ticker, `known_at` its fetch time. Their
static listing starts at `calendar.start` (nominal; bars decide what
exists). A benchmark absent from the snapshot is returned in
`missing_benchmarks`.

**Instrument ids** (ADR 0015 seam 6). Every `security_id` column in the
journal and the backtest is read as an *instrument id*; for a share the
instrument id equals the security id, so today's rows need no change. A
future `instruments` table issues ids in the same namespace with a type
prefix and `INSTRUMENT_ID_SEPARATOR` (`:`), as `BENCHMARK_PREFIX` (`BENCH`)
already does for benchmarks; `securities` stays the equity master. The
master's own id derivation — `primary_security_id` and the `{base}-{n}`
class ids — refuses an input holding the separator, so it can never mint an
id whose prefix is an instrument type. The one `:` a derived class id may
hold is the class separator between its CIK and its title slug; the token
before it is always a CIK, never a type.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, cast

import duckdb
import polars as pl

from tradepartner.adapters.filings import (
    CompanySnapshotEntry,
    CoverListing,
    CoverPage,
    DelistingFiling,
    FilenameListing,
    FilingIndexEntry,
    FilingSource,
)
from tradepartner.calendar import all_sessions, is_session, next_session, previous_session
from tradepartner.config import Settings, parse_chains
from tradepartner.store.asof import _EXCHANGE_TZ, _LISTING_KEY, _latest_as_of, _validate_t
from tradepartner.store.db import insert_row
from tradepartner.store.filename_listings import (
    ClassTicker,
    FilenameClassConflict,
    IndependentReading,
    confirm_filename_listings,
    is_filename_listing_refused,
    is_filename_symbol,
    normalize_ticker,
)
from tradepartner.store.journal import CLOSING_STOP_STATES
from tradepartner.store.listing_reviews import ReviewedListing, reviewed_listings
from tradepartner.timeutil import ensure_tz_aware_utc

_EDGAR = "edgar"
_CONFIG = "config"
#: The separator between an instrument id's type prefix and the rest
#: (ADR 0015 seam 6), as `BENCH:<ticker>` has used since T8.
INSTRUMENT_ID_SEPARATOR = ":"
#: The type prefix of a benchmark's instrument id.
BENCHMARK_PREFIX = "BENCH"
_STATIC_LISTING_COLUMNS = frozenset({"ticker", "exchange"})
#: A new 12(b) registration: near a Form 25, it marks the relisted shares as new equity.
_NEW_REGISTRATION_FORMS = frozenset({"8-A12B"})
#: A deregistration: near a Form 25, the old class was exchanged in a reorganisation
#: or merger, so an 8-A12B there registers the same holders' shares, not new equity (#834).
_DEREGISTRATION_FORMS = frozenset({"15-12B", "15-12G"})
#: A successor issuer's 12(b) registration (Rule 12g-3): the class is listed again (#834).
_SUCCESSOR_ISSUER_FORMS = frozenset({"8-K12B"})
_MARKER_FORMS = _NEW_REGISTRATION_FORMS | _DEREGISTRATION_FORMS | _SUCCESSOR_ISSUER_FORMS
#: Days from filing to effect when a Form 25 states none (Rule 12d2-2), as in `store.delistings`.
_DEFAULT_EFFECTIVE_DAYS = 10

Row = dict[str, Any]


@dataclass(frozen=True)
class MasterBuild:
    """Rows for `securities` and `listings`, plus what could not be attached."""

    securities: tuple[Row, ...]
    listings: tuple[Row, ...]
    unmatched_snapshot: tuple[CompanySnapshotEntry, ...]
    missing_benchmarks: tuple[str, ...]
    unlisted_securities: tuple[str, ...] = ()
    successions: tuple[Succession, ...] = ()
    class_titles: tuple[ClassTitle, ...] = ()
    shown: tuple[ShownSpan, ...] = ()
    filename_counts: Mapping[str, int] = field(default_factory=dict)
    filename_form25_accessions: tuple[str, ...] = ()
    filename_enabled: bool = False
    #: CIKs whose filename readings name one ticker for two classes (#2929):
    #: each failed closed (no `filing_name` row), in build order.
    filename_conflict_ciks: tuple[str, ...] = ()
    #: `successor_chains` rows `build_chains` derives for `master.chains`
    #: entries (#821), and the entries that derive none with their reason.
    chains: tuple[Chain, ...] = ()
    chain_refusals: tuple[ChainRefusal, ...] = ()
    #: Name changes (`symbol_changes`) judged for a missing new-ticker
    #: listing row (#3057): the refusals with their reasons; the rows that
    #: passed are in `listings` (`provenance = 'snapshot'`).
    rename_refusals: tuple[RenameRefusal, ...] = ()
    #: Reviewed listing rows (`store.listing_reviews`, #3293) the build left
    #: out, as `(entry, reason)`: `not_yet_known` (the cited filing was
    #: accepted after `ingested_at`) or `no_security` (the build holds no
    #: such security). A row the build derives itself is left out silently.
    reviewed_skipped: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ShownSpan:
    """A run of a CIK's consecutive cover pages that all show one class,
    from `first_at` to `last_at` (the first and last page's acceptance; a
    page listing nothing is skipped, never a break). A class missing from a
    page starts a new span when it shows again. Lets a reader tell, at any
    `t`, whether a class was shown on a page known at `t` after another
    class first appeared (#1165: a de-SPAC's old common class never is)."""

    security_id: str
    first_at: datetime
    last_at: datetime


@dataclass(frozen=True)
class ClassTitle:
    """A title a class showed on a cover page, known from `known_at` (that
    page's acceptance), once per class and title. A listing row keeps only
    the title of the page that first showed its pair; a later retitling
    ("Common Stock" to "Class A Common Stock" for one pair) is here (#1166)."""

    security_id: str
    title: str
    known_at: datetime


@dataclass(frozen=True)
class Succession:
    """New equity listed after a Form 25 (#820): `security_id` succeeds
    `predecessor_id`, known from `known_at` (the relisting cover page)."""

    predecessor_id: str
    security_id: str
    known_at: datetime


#: The forms a successor issuer files for a 1:1 successor-CIK reorganisation
#: (#821): an 8-K12B (Section 12(b)) or an 8-K12G3 (Section 12(g)), original
#: or amendment.
SUCCESSOR_EVIDENCE_FORMS: tuple[str, ...] = ("8-K12B", "8-K12B/A", "8-K12G3", "8-K12G3/A")

#: Why a `master.chains` entry derives no `successor_chains` row (#821), named
#: on the run row under `chains_refused`.
NO_EVIDENCE = "no_evidence"
NO_SECURITY = "no_security"
NO_LISTING = "no_listing"
SPAC_PREDECESSOR = "spac"
HELD_PREDECESSOR = "held"
UNJUDGED = "unjudged"


@dataclass(frozen=True)
class Chain:
    """One derived `successor_chains` row (#821): `successor_id` continues
    `predecessor_id`, known at `known_at` (the latest of the four evidence
    stamps), on the strength of `evidence_accession` in `evidence_form`."""

    predecessor_id: str
    successor_id: str
    evidence_accession: str
    evidence_form: str
    known_at: datetime
    ingested_at: datetime

    def row(self) -> Row:
        """The stored `successor_chains` row, its `ingested_at` the run's
        clock, its `source` `edgar` and its `provenance` `filing`."""
        return {
            "predecessor_id": self.predecessor_id,
            "successor_id": self.successor_id,
            "evidence_accession": self.evidence_accession,
            "evidence_form": self.evidence_form,
            "retracted": False,
            "withdrawn_known_at": None,
        } | _row(self.known_at, self.ingested_at, _EDGAR, "filing")


@dataclass(frozen=True)
class ChainRefusal:
    """A `master.chains` entry that derives no row (#821): `reason` is one of
    `NO_EVIDENCE`, `NO_SECURITY`, `NO_LISTING`, `SPAC_PREDECESSOR`,
    `HELD_PREDECESSOR` or `UNJUDGED`, named with the ids on the run row."""

    predecessor_id: str
    successor_id: str
    reason: str

    def describe(self) -> str:
        return f"{self.successor_id}={self.reason}"


@dataclass(frozen=True)
class ChainBuild:
    """`Chain` rows and `ChainRefusal`s `build_chains` derives (#821)."""

    chains: tuple[Chain, ...]
    refusals: tuple[ChainRefusal, ...]


@dataclass(frozen=True)
class _Stop:
    """A Form 25 that ended a class's listing on one exchange."""

    after: date  # the first session a later row of the class may start
    effective_after: date  # the first session after the delisting took effect
    window_start: date  # the earliest session of an 8-A12B that marks new equity
    filed_at: datetime  # the Form 25's acceptance
    since: datetime | None  # the last cover page showing the class before it
    effective_on: date  # the day the delisting took effect
    reorg_start: date  # sessions of an 8-K12B or Form 15 that belong to it
    reorg_end: date
    form: str = (
        ""  # the Form 25's form (#3056: only an exchange's 25-NSE ends new equity elsewhere)
    )


#: Acceptances per marker form (`_MARKER_FORMS`) of one CIK.
_Marks = Mapping[str, Sequence[datetime]]


def _registered(stop: _Stop, until: datetime, marks: _Marks) -> bool:
    """An 8-A12B accepted from `stop.window_start` to `until`."""
    return any(
        stop.window_start <= session_of(at) and at <= until
        for form in _NEW_REGISTRATION_FORMS
        for at in marks.get(form, ())
    )


def _deregistered(stop: _Stop, until: datetime, marks: _Marks, *, windowed: bool = True) -> bool:
    """A Form 15 accepted by `until` inside the stop's reorganisation window
    (or, with `windowed=False`, any time from the window's start)."""
    return any(
        stop.reorg_start <= session_of(at)
        and (not windowed or session_of(at) <= stop.reorg_end)
        and at <= until
        for form in _DEREGISTRATION_FORMS
        for at in marks.get(form, ())
    )


def _new_equity_elsewhere(stop: _Stop, until: datetime, marks: _Marks) -> bool:
    """True when shares a cover page accepted at `until` lists only on
    another exchange than `stop`'s are new equity, not a transfer (#3056,
    GPOR): an 8-A12B accepted from the session after the delisting took
    effect (`stop.effective_after`) to `until`, no Form 15 in the
    reorganisation window, and the stop an exchange's `25-NSE` (a strike:
    GPOR's), never an issuer's own `25` (a voluntary withdrawal, how an
    exchange transfer is filed), so an issuer's later 8-A12B (its own new
    listing, a note registration) after a transfer never splits it."""
    if not stop.form.startswith("25-NSE"):
        return False
    return any(
        stop.effective_after <= session_of(at) and at <= until
        for form in _NEW_REGISTRATION_FORMS
        for at in marks.get(form, ())
    ) and not _deregistered(stop, until, marks)


def _new_equity(stop: _Stop, until: datetime, marks: _Marks) -> bool:
    """True when the shares listed again after `stop` (evidence accepted at
    `until`) are new equity: an 8-A12B from `stop.window_start` to `until`
    and no Form 15 in the reorganisation window (#820, #834)."""
    return _registered(stop, until, marks) and not _deregistered(stop, until, marks)


def _registration_start(floor: date, until: datetime, marks: _Marks) -> date | None:
    """The session after the earliest 8-A12B accepted from `floor` to `until`:
    the first session the new equity can trade, which the relisting's own
    registration shows before any cover page does (#3362: HTZ, GPOR, GTX).
    Uses only filings accepted by `until`, the cover page that settles it."""
    days = [
        at.astimezone(_EXCHANGE_TZ).date()
        for form in _NEW_REGISTRATION_FORMS
        for at in marks.get(form, ())
        if floor <= session_of(at) and at <= until
    ]
    return next_session(min(days)) if days else None


_Pairs = frozenset[tuple[str, str]]


def _moved_new_equity(
    cls: _Class, item: CoverListing, page: CoverPage, marks: _Marks
) -> tuple[str, _Stop] | None:
    """`(exchange, stop)` of `cls`'s pending Form 25 on another exchange
    when `item` lists new equity in its place (#3056): the page shows none
    of the class's tickers on that exchange, `item` is on another one, the
    page is from the session after the delisting took effect, and
    `_new_equity_elsewhere` holds. `None` otherwise (a transfer)."""
    valid_from = session_of(page.accepted_at)
    for exchange, stop in sorted(cls.ended.items()):
        if exchange == item.exchange or valid_from < stop.effective_after:
            continue
        tickers = {ticker for ticker, ex in cls.pairs if ex == exchange}
        if any(i.exchange == exchange and i.ticker in tickers for i in page.listings):
            continue  # the class is relisted on its own exchange: that item decides
        if _new_equity_elsewhere(stop, page.accepted_at, marks):
            return exchange, stop
    return None


@dataclass
class _Class:
    security_id: str
    known_at: datetime
    titles: set[str] = field(default_factory=set)
    pairs: _Pairs = frozenset()  # (ticker, exchange) on the latest cover page showing it
    history: list[tuple[datetime, _Pairs]] = field(default_factory=list)
    first_listing: tuple[str, str, date, datetime] | None = None  # + the row's known_at
    #: The ticker and start of its latest companies-snapshot row (#2291).
    snapshot_span: tuple[str, date] | None = None
    exchanges: set[str] = field(default_factory=set)  # exchanges of its cover-page rows
    pair_titles: dict[tuple[str, str], str] = field(default_factory=dict)  # latest title per pair
    delisted_on: set[str] = field(default_factory=set)  # exchanges a Form 25 named
    ended: dict[str, _Stop] = field(default_factory=dict)  # Form 25s no cover page followed yet
    retired: bool = False  # succeeded by new equity: takes no later cover-page item

    def pairs_at(self, t: datetime) -> _Pairs:
        """The pairs this class showed on the latest cover page known at `t`."""
        shown: _Pairs = frozenset()
        for known_at, pairs in self.history:
            if known_at <= t:
                shown = pairs
        return shown

    def first_listing_at(self, t: datetime) -> tuple[str, str, date] | None:
        if self.first_listing is None or self.first_listing[3] > t:
            return None
        return self.first_listing[:3]


def _refuse_separator(value: str, what: str) -> None:
    """Refuse an input that would put the instrument-id separator into a
    derived id, so the master's own derivation can never mint a prefixed id."""
    if INSTRUMENT_ID_SEPARATOR in value:
        raise ValueError(
            f"{what} {value!r} holds the instrument-id separator {INSTRUMENT_ID_SEPARATOR!r}"
        )


def primary_security_id(cik: str) -> str:
    """The `security_id` of a CIK's first class.

    Raises `ValueError` when the CIK holds the separator: the derived id
    would then read as a prefixed instrument id.
    """
    _refuse_separator(cik, "cik")
    return cik


def security_cik(security_id: str) -> str:
    """The CIK a master `security_id` belongs to: the id before its `:`
    class separator or its `@` successor separator, never its first ten
    characters (#1838)."""
    return re.split(r"[:@]", security_id, maxsplit=1)[0]


def _numbered_id(base: str, taken: Collection[str]) -> str:
    """`base`, then `{base}-{n}` for the first `n` whose id is free.

    The caller refuses the separator on the parts that name the id, so a
    derived id can never carry an instrument-type prefix.
    """
    security_id, n = base, 1
    while security_id in taken:
        n += 1
        security_id = f"{base}-{n}"
    return security_id


#: Title words that mark a common-equity class, preferred as a CIK's primary.
_COMMON_WORDS = ("common", "ordinary", "capital stock")


def _norm_title(title: str) -> str:
    head = title.lower().split(",", 1)[0]
    return " ".join(re.sub(r"[^a-z0-9%]+", " ", head).split())


#: Whole-word common titles added under `edgar.title_fallback` (#1682 lever H,
#: T194): "Registered Shares" is the Swiss and Irish form of common stock
#: (Garmin, Bunge). "Ordinary shares" is already named by `_COMMON_WORDS`.
_FALLBACK_COMMON = re.compile(r"\bregistered shares?\b")


def _is_common(title: str, *, whole_words: bool = False) -> bool:
    """True when the title head names common equity. `whole_words` (the
    `edgar.title_fallback` reading) also accepts "Registered Shares"."""
    norm = _norm_title(title)
    if any(word in norm for word in _COMMON_WORDS):
        return True
    return whole_words and _FALLBACK_COMMON.search(norm) is not None


_NOTE_CLASS = re.compile(r"\b(?:notes?|debentures?)\b")


def _is_note_class(title: str) -> bool:
    """True when the title names a debt class (notes, debentures) and no
    common equity. Such a class never takes the main id (#3390)."""
    norm = _norm_title(title)
    return _NOTE_CLASS.search(norm) is not None and not _is_common(title, whole_words=True)


def _session_on_or_after(day: date) -> date:
    return day if is_session(day) else next_session(day)


def first_session(settings: Settings) -> date:
    """The calendar's first session. `calendar.start` need not be one, and
    the calendar raises (`DateOutOfBounds`, a `ValueError`) for any day
    before its first session, so step forward from it."""
    day = settings.calendar.start
    while day <= settings.calendar.end:
        try:
            if is_session(day):
                return day
        except ValueError:
            pass
        day += timedelta(days=1)
    raise ValueError("calendar.start..calendar.end holds no session")


def session_of(instant: datetime) -> date:
    """The New York day of an instant, advanced to the next trading session."""
    return _session_on_or_after(instant.astimezone(_EXCHANGE_TZ).date())


#: Words that make a title mentioning common stock something else
#: ("Warrants to purchase Common Stock", "Units, each of one share ...").
#: `store.delistings` imports these from here (it already imports this module).
_NOT_COMMON_WORDS = ("warrant", "right", "unit", "preferred", "depositary", "note", "debenture")


def _is_plain_common(title: str) -> bool:
    norm = _norm_title(title)
    return _is_common(title) and not any(word in norm for word in _NOT_COMMON_WORDS)


#: Separators between the classes one Form 25 title names (#1163): "Common
#: stock and warrants", "Class A Common Stock; Units, each consisting of ...".
_TITLE_PARTS = re.compile(r"[;,]|\s+(?:and|&)\s+")
#: Words that, before a part's first common word, make it a description of
#: another class ("each consisting of one share of Class A common stock",
#: "exercisable for one-half of one share of Common Stock"), not a class name.
_DESCRIPTION_WORDS = frozenset({"each", "one", "of", "for", "into", "to"})


def _named_common_titles(title: str) -> tuple[str, ...]:
    """The normalised plain-common class names `title` lists (#1163), in
    order: each part between `;`, `,`, "and" or "&", parentheses dropped,
    that is plain common and no description of another class."""
    names: list[str] = []
    for part in _TITLE_PARTS.split(re.sub(r"\([^)]*\)", " ", title)):
        norm = _norm_title(part)
        if not norm or not _is_plain_common(norm):
            continue
        first = min(norm.find(word) for word in _COMMON_WORDS if word in norm)
        if _DESCRIPTION_WORDS.isdisjoint(norm[:first].split()) and norm not in names:
            names.append(norm)
    return tuple(names)


#: A listing title's tail naming the units (or SAIL securities) a class also
#: trades inside: "Class A common stock included as part of the units" is a
#: SPAC's common class, the shares themselves (#3084).
_UNIT_COMPONENT = re.compile(
    r"[\s,]*\b(?:included|includes)\s+(?:as\s+(?:a\s+)?part\s+of|in)\s+"
    r"(?:the\s+|each\s+)?(?:units?\b|sail\S*\s+securities\b).*\Z",
    re.IGNORECASE | re.DOTALL,
)


#: `_NOT_COMMON_WORDS` at a word start ("Community Bancorp" names no unit),
#: plus the words of other classes that describe themselves against common
#: stock ("Preference Shares, convertible into Common Stock", "Subscription
#: Receipts, each exchangeable for one common share", EDGAR's "Depository").
#: Read by `_form25_title` only; `_NOT_COMMON_WORDS` is unchanged.
_OTHER_CLASS_WORD = re.compile(
    r"\b(?:"
    + "|".join(
        (
            *_NOT_COMMON_WORDS,
            "preference",
            "depository",
            "exchangeable",
            "convertible",
            "receipt",
            "subscription",
            "option",
            "bond",
            "trust",
            "interest",
        )
    )
    + ")",
    re.IGNORECASE,
)
#: A title that is a company name or par value, then a class name:
#: "HD Supply Holdings, Inc. common stock, par value ...", "ShockWave Medical
#: Inc., common stock ...", "$.01 Par Value, Common Stock". The head holds at
#: most one comma and ends in a legal suffix or a par value; `rest` starts
#: with the class name itself.
_NAME_THEN_CLASS = re.compile(
    r"\A(?P<head>[^,]*?(?:,[^,]*?)?\b(?:inc|incorporated|corp|corporation|co|company|"
    r"ltd|limited|llc|plc|holdings|group|bancorp|par\s+value|no\s+par)\.?)\s*,?\s+"
    r"(?P<rest>(?:(?:class|series)\s+[a-z0-9]{1,2}\s+)?(?:common|ordinary|capital\s+stock)"
    r"\b.*)\Z",
    re.IGNORECASE | re.DOTALL,
)


def _form25_title(title: str) -> str:
    """`title` as Form 25 class matching reads it (#3084), never as a
    class's identity (`_norm_title`, which names ids, is unchanged):

    - a unit-component tail is dropped ("Class A common stock included as
      part of the units" reads "Class A common stock");
    - a title naming no other class (`_OTHER_CLASS_WORD`) whose head before
      the first comma names no common equity reads from its class name only
      when the head is a company name or a par value (`_NAME_THEN_CLASS`).
      A description after a comma ("Shares, convertible into Common Stock")
      is never read as the class.

    Anything else is returned as it is."""
    cut = _UNIT_COMPONENT.sub("", title)
    if _is_common(cut) or _OTHER_CLASS_WORD.search(cut):
        return cut
    match = _NAME_THEN_CLASS.match(cut.strip())
    return match.group("rest") if match else cut


def _form25_classes[K](title: str, classes: Mapping[K, Collection[str | None]]) -> tuple[K, ...]:
    """The keys of `classes` (each class listed on the Form 25's exchange,
    with its titles there; `None` is an untitled row) that a Form 25
    titled `title` delists, or `()` if that is not certain. Shared by
    `_delisted_classes` and `store.delistings`, so a Form 25 ends the
    class it re-arms for relisting (#820).

    1. A title naming two or more common classes (#1163: "Class A Common
       Stock and Class B Common Stock") delists each if every one matches
       exactly one class by title up to the first comma.
    2. A title that is not itself plain common but names one common class
       among others ("Units, Class A Common Stock and Warrants") resolves
       through that name first: the class with that title, else the one
       class whose titles are all plain common.
    3. Otherwise the one class with the whole title up to the first comma
       (so a filing whose named classes do not all resolve keeps what an
       exact title match gives, never a guessed class); failing that, for a
       plain-common title naming at most one class, the one class whose
       titles are all plain common.
    Anything else is `()`: never a guess.

    4. Only when 1-3 resolve nothing, 1-3 again with every title, the
       filing's and the classes', read through `_form25_title` (#3084), so
       a filing resolved today keeps exactly its classes."""
    found = _form25_classes_read(title, classes)
    if found:
        return found
    return _form25_classes_read(
        _form25_title(title),
        {
            key: [None if t is None else _form25_title(t) for t in titles]
            for key, titles in classes.items()
        },
    )


def _form25_classes_read[K](
    title: str, classes: Mapping[K, Collection[str | None]]
) -> tuple[K, ...]:
    """`_form25_classes`' rules 1-3 over the titles as given."""

    def by_title(name: str) -> list[K]:
        return [
            key
            for key, titles in classes.items()
            if any(t is not None and _norm_title(t) == name for t in titles)
        ]

    def only_common() -> list[K]:
        common = [
            key
            for key, titles in classes.items()
            if all(t is None or _is_plain_common(t) for t in titles)
        ]
        return common if len(common) == 1 else []

    named = _named_common_titles(title)
    plain = _is_plain_common(title)
    if len(named) > 1:
        found = [by_title(name) for name in named]
        if all(len(keys) == 1 for keys in found):
            return tuple(dict.fromkeys(keys[0] for keys in found))
    elif named and not plain:
        exact = by_title(named[0])
        if len(exact) == 1:
            return (exact[0],)
        if not exact and (common := only_common()):
            return (common[0],)
    exact = by_title(_norm_title(title))
    if len(exact) == 1:
        return (exact[0],)
    if exact or not plain or len(named) > 1:
        return ()
    common = only_common()
    return (common[0],) if common else ()


def _delisted_classes(classes: Sequence[_Class], filing: DelistingFiling) -> list[_Class]:
    """The live classes `filing` delists (`_form25_classes`), only among
    classes already listed on its exchange; empty if not certain."""
    on_exchange = [c for c in classes if not c.retired and filing.exchange in c.exchanges]
    keys = _form25_classes(filing.class_title, dict(enumerate(c.titles for c in on_exchange)))
    return [on_exchange[key] for key in keys]


def _sessions_around(session: date, sessions: int) -> tuple[date, date]:
    low = high = session
    for _ in range(sessions):
        low, high = previous_session(low), next_session(high)
    return low, high


def _stop(filing: DelistingFiling, settings: Settings, since: datetime | None) -> _Stop:
    session = session_of(filing.accepted_at)
    filed_on = filing.accepted_at.astimezone(_EXCHANGE_TZ).date()
    effective = filing.effective_on or filed_on + timedelta(days=_DEFAULT_EFFECTIVE_DAYS)
    window_start, _ = _sessions_around(session, settings.master.transfer_window_sessions)
    reorg_start, reorg_end = _sessions_around(
        session, settings.master.reorganisation_window_sessions
    )
    return _Stop(
        next_session(session),
        next_session(effective),
        window_start,
        filing.accepted_at,
        since,
        effective,
        reorg_start,
        reorg_end,
        filing.form,
    )


#: One dated record in a CIK's timeline: a Form 25, an 8-K12B, a snapshot fetch.
_Event = tuple[datetime, int, str, "DelistingFiling | CompanySnapshotEntry | None"]


def _row(known_at: datetime, ingested_at: datetime, source: str, provenance: str) -> Row:
    if known_at > ingested_at:
        raise ValueError(f"known_at {known_at.isoformat()} is after ingested_at")
    return {
        "known_at": known_at,
        "ingested_at": ingested_at,
        "source": source,
        "provenance": provenance,
    }


class _Builder:
    def __init__(self, settings: Settings, ingested_at: datetime) -> None:
        self.settings = settings
        self.ingested_at = ingested_at
        self.static = set(settings.master.static_columns) >= _STATIC_LISTING_COLUMNS
        self.securities: list[Row] = []
        self.listings: list[Row] = []
        # #2927: `listings` by `security_cik`, in `listings` order, so a
        # per-CIK read is never a walk of every row the build has made.
        self._listings_by_cik: dict[str, list[Row]] = defaultdict(list)
        self.unmatched: list[CompanySnapshotEntry] = []
        self.successions: list[Succession] = []
        self.class_titles: dict[tuple[str, str], ClassTitle] = {}  # first per (id, title)
        self.shown: list[ShownSpan] = []
        #: Each CIK's cover-page acceptances, in the order built (#3363).
        self.pages: dict[str, list[datetime]] = defaultdict(list)
        #: `listings` by class id, and the `filing` ones by (ticker, exchange),
        #: kept as rows are made so `_split_offs` never walks them all (#3363).
        self.class_rows: dict[str, list[Row]] = defaultdict(list)
        self.filed_pairs: dict[tuple[str, str], list[Row]] = defaultdict(list)

    def security(
        self,
        security_id: str,
        cik: str,
        name: str,
        known_at: datetime,
        *,
        source: str = _EDGAR,
        provenance: str = "filing",
        benchmark: bool = False,
    ) -> None:
        self.securities.append(
            {"security_id": security_id, "cik": cik, "name": name, "benchmark": benchmark}
            | _row(known_at, self.ingested_at, source, provenance)
        )

    def listing(
        self,
        security_id: str,
        ticker: str,
        exchange: str,
        class_title: str | None,
        valid_from: date,
        known_at: datetime,
        *,
        source: str = _EDGAR,
        provenance: str = "filing",
    ) -> None:
        row = {
            "security_id": security_id,
            "ticker": ticker,
            "exchange": exchange,
            "class_title": class_title,
            "valid_from": valid_from,
        } | _row(known_at, self.ingested_at, source, provenance)
        self.listings.append(row)
        self.class_rows[security_id].append(row)
        if provenance == "filing":
            self.filed_pairs[(ticker, exchange)].append(row)
        self._listings_by_cik[security_cik(security_id)].append(row)

    def cik_listings(self, cik: str) -> Sequence[Row]:
        """`[row for row in self.listings if security_cik(row["security_id"]) == cik]`,
        without the walk (#2927)."""
        return self._listings_by_cik.get(cik, ())

    def cover_pages(
        self,
        first: FilingIndexEntry,
        pages: Sequence[CoverPage],
        delistings: Sequence[DelistingFiling] = (),
        marks: _Marks | None = None,
        fetches: Sequence[CompanySnapshotEntry] = (),
    ) -> list[_Class]:
        """Classes and their cover-page listings for one CIK; `delistings`
        are its Form 25s, `marks` its marker filings (`_MARKER_FORMS`) and
        `fetches` its companies-snapshot entries (every fetch)."""
        cik = first.cik
        marks = marks or {}
        classes: list[_Class] = []
        open_spans: dict[str, int] = {}  # security_id -> its span on the previous page
        # Form 25s, 8-K12Bs and snapshot fetches in time order (in that order on a tie).
        events: list[_Event] = [(f.accepted_at, 0, f.accession, f) for f in delistings]
        events += [
            (at, 1, "", None) for form in _SUCCESSOR_ISSUER_FORMS for at in marks.get(form, ())
        ]
        events += [(e.fetched_at, 2, e.ticker, e) for e in fetches]
        events.sort(key=lambda e: e[:3])
        for page in sorted(pages, key=lambda p: (p.accepted_at, p.accession)):
            while events and events[0][0] < page.accepted_at:
                self._event(first, classes, events.pop(0), marks)
            self.pages[cik].append(page.accepted_at)
            known_at = max(page.accepted_at, first.accepted_at)
            valid_from = session_of(page.accepted_at)
            shown: dict[str, set[tuple[str, str]]] = defaultdict(set)
            claimed: dict[str, str] = {}  # security_id -> ticker it took on this page
            starts: dict[tuple[str, str], date] = {}  # (security_id, exchange) -> row start
            items = list(page.listings)
            if not classes:  # the primary is the first common class, else the first
                title_fallback = self.settings.edgar.title_fallback
                items.sort(key=lambda item: not _is_common(item.title, whole_words=title_fallback))
            for item in items:
                live = [c for c in classes if not c.retired]
                cls = _match(live, item, claimed)
                if cls is None:
                    cls = self._new_class(first, item, classes, known_at)
                relisted = False
                stop = cls.ended.get(item.exchange)
                elsewhere = (
                    _moved_new_equity(cls, item, page, marks)
                    if stop is None and (cls.security_id, item.exchange) not in starts
                    else None
                )
                if elsewhere is not None:  # new equity listed on another exchange (#3056)
                    relisted = True
                    old_exchange, old_stop = elsewhere
                    del cls.ended[old_exchange]
                    registered = _registration_start(
                        old_stop.effective_after, page.accepted_at, marks
                    )
                    start = max(
                        min(valid_from, registered or valid_from),
                        old_stop.after,
                        old_stop.effective_after,
                    )
                    cls = self._successor(first, cls, start, classes, known_at)
                    starts[(cls.security_id, item.exchange)] = start
                elif stop is not None and (cls.security_id, item.exchange) not in starts:
                    new_equity = _new_equity(stop, page.accepted_at, marks)
                    # Before the delisting takes effect the old shares still
                    # trade, so the page relists only new equity (whose row
                    # starts after the effective day anyway).
                    if new_equity or valid_from >= stop.effective_after:
                        relisted = True
                        del cls.ended[item.exchange]
                        start = max(valid_from, stop.after)
                        if new_equity:
                            registered = _registration_start(
                                stop.window_start, page.accepted_at, marks
                            )
                            start = max(
                                min(valid_from, registered or valid_from),
                                stop.after,
                                stop.effective_after,
                            )
                            cls = self._successor(first, cls, start, classes, known_at)
                        starts[(cls.security_id, item.exchange)] = start
                start = starts.get((cls.security_id, item.exchange), valid_from)
                claimed[cls.security_id] = item.ticker
                cls.titles.add(_norm_title(item.title))
                key = (cls.security_id, item.title)
                if key not in self.class_titles:
                    self.class_titles[key] = ClassTitle(cls.security_id, item.title, known_at)
                pair = (item.ticker, item.exchange)
                shown_already = pair in shown[cls.security_id]
                shown[cls.security_id].add(pair)
                if not shown_already:
                    cls.pair_titles[pair] = item.title
                if (relisted or pair not in cls.pairs) and not shown_already:
                    self.listing(cls.security_id, *pair, item.title, start, known_at)
                    cls.exchanges.add(item.exchange)
                    if cls.first_listing is None:
                        cls.first_listing = (item.ticker, item.exchange, start, known_at)
            for cls in classes:
                if cls.security_id in shown:
                    cls.pairs = frozenset(shown[cls.security_id])
                    cls.history.append((known_at, cls.pairs))
                    # A Form 25 on an exchange the page no longer lists for the
                    # class was a move (a transfer), not a pause before a relisting.
                    listed_on = {exchange for _, exchange in cls.pairs}
                    for exchange in [e for e in cls.ended if e not in listed_on]:
                        del cls.ended[exchange]
            if shown:
                self._spans(classes, shown, open_spans, known_at)
        for event in events:  # after the last cover page
            self._event(first, classes, event, marks)
        if not classes:
            classes.append(_Class(primary_security_id(cik), first.accepted_at))
        return classes

    def _spans(
        self,
        classes: list[_Class],
        shown: Mapping[str, object],
        open_spans: dict[str, int],
        known_at: datetime,
    ) -> None:
        """Extend the span of each class `shown` on this page (known at
        `known_at`) that was shown on the previous page, else open one;
        close the span of every class the page leaves out."""
        for cls in classes:
            sid = cls.security_id
            if sid not in shown:
                open_spans.pop(sid, None)
            elif sid in open_spans:
                i = open_spans[sid]
                self.shown[i] = ShownSpan(sid, self.shown[i].first_at, known_at)
            else:
                open_spans[sid] = len(self.shown)
                self.shown.append(ShownSpan(sid, known_at, known_at))

    def _event(
        self, first: FilingIndexEntry, classes: list[_Class], event: _Event, marks: _Marks
    ) -> None:
        """A Form 25 (recorded, and relisted at once if an 8-K12B since the
        class's last cover page and inside its reorganisation window precedes
        it), an 8-K12B inside a pending Form 25's window (relists it), or a
        snapshot fetch (relists a pending Form 25's ticker; see the module
        docstring). Never an 8-K12B with an 8-A12B near the Form 25: that
        registers another exchange (a transfer) or new equity, which only a
        cover page settles (CTO, #834)."""
        at, _, _, record = event
        if isinstance(record, DelistingFiling):
            for cls, stop in self._delisting(classes, record):
                successor_issuer = any(
                    (stop.since is None or a > stop.since)
                    and a <= at
                    and stop.reorg_start <= session_of(a)
                    for form in _SUCCESSOR_ISSUER_FORMS
                    for a in marks.get(form, ())
                )
                if successor_issuer and not _registered(stop, at, marks):
                    self._relist(first, classes, cls, record.exchange, at, "filing", marks)
            return
        lag = timedelta(days=self.settings.master.snapshot_relisting_lag_days)
        for cls in [c for c in classes if not c.retired]:
            for exchange, stop in list(cls.ended.items()):
                if stop.filed_at >= at:
                    continue
                if record is None:  # an 8-K12B
                    if session_of(at) <= stop.reorg_end and not _registered(stop, at, marks):
                        self._relist(first, classes, cls, exchange, at, "filing", marks)
                    continue
                tickers = {ticker for ticker, ex in cls.pairs if ex == exchange}
                if (
                    record.exchange == exchange
                    and record.ticker in tickers
                    and at.astimezone(_EXCHANGE_TZ).date() >= stop.effective_on + lag
                    and not _deregistered(stop, at, marks, windowed=False)
                ):
                    self._relist(first, classes, cls, exchange, at, "snapshot", marks)

    def _relist(
        self,
        first: FilingIndexEntry,
        classes: list[_Class],
        cls: _Class,
        exchange: str,
        known_at: datetime,
        provenance: str,
        marks: _Marks,
    ) -> None:
        """List `cls`'s last pairs on `exchange` again, known at `known_at`,
        from the session after its Form 25 took effect (#834): evidence
        other than a cover page (an 8-K12B, a companies snapshot)."""
        stop = cls.ended.pop(exchange)
        pairs = sorted(pair for pair in cls.pairs if pair[1] == exchange)
        if not pairs:
            return
        start = max(stop.after, stop.effective_after)
        target = cls
        if _new_equity(stop, known_at, marks):
            target = self._successor(first, cls, start, classes, known_at)
            target.pairs = frozenset(pairs)
            target.history.append((known_at, target.pairs))
            target.first_listing = (*pairs[0], start, known_at)
        for pair in pairs:
            title = None if provenance == "snapshot" else cls.pair_titles.get(pair)
            self.listing(target.security_id, *pair, title, start, known_at, provenance=provenance)
            target.exchanges.add(exchange)

    def _delisting(
        self, classes: list[_Class], filing: DelistingFiling
    ) -> list[tuple[_Class, _Stop]]:
        """Record `filing` on each class it delists, if they are certain."""
        stopped: list[tuple[_Class, _Stop]] = []
        for cls in _delisted_classes(classes, filing):
            if filing.form.endswith("/A") and filing.exchange in cls.delisted_on:
                continue  # amends a Form 25 already counted
            cls.delisted_on.add(filing.exchange)
            since = cls.history[-1][0] if cls.history else None
            stop = _stop(filing, self.settings, since)
            cls.ended[filing.exchange] = stop
            stopped.append((cls, stop))
        return stopped

    def _successor(
        self,
        first: FilingIndexEntry,
        old: _Class,
        start: date,
        classes: list[_Class],
        known_at: datetime,
    ) -> _Class:
        """New equity succeeding `old` from `start` (its own security)."""
        base = f"{first.cik}@{start.isoformat()}"
        _refuse_separator(base, "successor base")
        taken = {c.security_id for c in classes}
        security_id = _numbered_id(base, taken)
        cls = _Class(security_id, known_at, titles=set(old.titles))
        old.retired = True
        self.security(security_id, first.cik, first.company_name, known_at)
        self.successions.append(Succession(old.security_id, security_id, known_at))
        classes.append(cls)
        return cls

    def _new_class(
        self, first: FilingIndexEntry, item: CoverListing, classes: list[_Class], known_at: datetime
    ) -> _Class:
        # A notes-only issuer's first note takes a suffixed id, not the main
        # id, so a master-retract of the main id's rows is not re-derived by
        # the next write (#3390). The main id keeps its `securities` row.
        if not classes and not _is_note_class(item.title):
            cls = _Class(primary_security_id(first.cik), first.accepted_at)
        else:
            slug = re.sub(r"[^a-z0-9]+", "-", _norm_title(item.title).replace("%", "pct"))
            _refuse_separator(slug, "class slug")
            base = f"{primary_security_id(first.cik)}{INSTRUMENT_ID_SEPARATOR}{slug.strip('-')}"
            taken = {c.security_id for c in classes}
            security_id = _numbered_id(base, taken)
            cls = _Class(security_id, known_at)
            self.security(security_id, first.cik, first.company_name, known_at)
        classes.append(cls)
        return cls

    def snapshot(self, classes: list[_Class], entries: list[CompanySnapshotEntry]) -> None:
        """Attach snapshot entries (sorted by fetch time) using only what the
        cover pages showed by each entry's `fetched_at`, so a row's presence
        never depends on a filing accepted after its own `known_at`."""
        pending: dict[str, tuple[str, str, date]] = {}
        for entry in entries:
            t = entry.fetched_at
            listed = [c for c in classes if c.pairs_at(t)]
            cls = next((c for c in listed if entry.ticker in {k for k, _ in c.pairs_at(t)}), None)
            same_fetch = sum(1 for e in entries if e.fetched_at == t)
            if cls is None and not listed and same_fetch == 1:
                # A CIK with no cover page yet and one ticker. A note class
                # (a suffixed id, #3390) not yet known at `t` is no home for it.
                first_cls = classes[0]
                if (
                    first_cls.security_id == primary_security_id(entry.cik)
                    or first_cls.known_at <= t
                ):
                    cls = first_cls
            if cls is None:
                self.unmatched.append(entry)
                continue
            first_listing = cls.first_listing_at(t)
            if cls.snapshot_span is not None:
                # A new ticker needs two matching fetches (#2295). Its span
                # starts at the first sighting but is known only at confirmation.
                ticker, since = cls.snapshot_span
                if entry.ticker == ticker:
                    pending.pop(cls.security_id, None)
                    continue
                if first_listing is None and session_of(t) > since:
                    candidate = pending.get(cls.security_id)
                    if (
                        candidate is not None
                        and candidate[:2] == (entry.ticker, entry.exchange)
                        and session_of(t) > candidate[2]
                    ):
                        self._snapshot_listing(cls, entry, candidate[2], "snapshot")
                        pending.pop(cls.security_id, None)
                    else:
                        pending[cls.security_id] = (entry.ticker, entry.exchange, session_of(t))
                else:
                    self.unmatched.append(entry)
                continue
            if first_listing is None:
                if self.static:
                    start, provenance = session_of(cls.known_at), "snapshot_static"
                else:
                    start, provenance = session_of(t), "snapshot"
                self._snapshot_listing(cls, entry, start, provenance)
            elif self.static:
                ticker, exchange, first_from = first_listing
                if (ticker, exchange) != (entry.ticker, entry.exchange):
                    self.unmatched.append(entry)
                elif session_of(cls.known_at) < first_from:
                    self._snapshot_listing(cls, entry, session_of(cls.known_at), "snapshot_static")

    def _snapshot_listing(
        self, cls: _Class, entry: CompanySnapshotEntry, start: date, provenance: str
    ) -> None:
        cls.snapshot_span = (entry.ticker, start)
        self.listing(
            cls.security_id,
            entry.ticker,
            entry.exchange,
            None,
            start,
            entry.fetched_at,
            provenance=provenance,
        )

    def benchmark(self, entry: CompanySnapshotEntry) -> None:
        security_id = f"{BENCHMARK_PREFIX}{INSTRUMENT_ID_SEPARATOR}{entry.ticker}"
        static_name = "name" in self.settings.master.static_columns
        name_prov = "snapshot_static" if static_name else "snapshot"
        self.security(
            security_id,
            entry.cik,
            entry.name,
            entry.fetched_at,
            benchmark=True,
            source=_CONFIG,
            provenance=name_prov,
        )
        if self.static:
            start, provenance = first_session(self.settings), "snapshot_static"
        else:
            start, provenance = session_of(entry.fetched_at), "snapshot"
        self.listing(
            security_id,
            entry.ticker,
            entry.exchange,
            None,
            start,
            entry.fetched_at,
            source=_CONFIG,
            provenance=provenance,
        )


def _match(classes: list[_Class], item: CoverListing, claimed: dict[str, str]) -> _Class | None:
    """The existing class `item` belongs to, among classes not yet claimed on
    this page: the class already holding this ticker and title on this page
    (a second exchange); else one matching both title and current ticker;
    else the only class with this title; else one with this current ticker.
    Title before ticker keeps two classes that swap tickers apart; the
    uniqueness rule keeps reordered same-titled series apart."""
    title = _norm_title(item.title)
    for cls in classes:
        if claimed.get(cls.security_id) == item.ticker and title in cls.titles:
            return cls
    free = [cls for cls in classes if cls.security_id not in claimed]
    by_ticker = [c for c in free if item.ticker in {ticker for ticker, _ in c.pairs}]
    exact = next((c for c in by_ticker if title in c.titles), None)
    if exact is not None:
        return exact
    # A title shared by several classes (preferred series that differ only
    # after the first comma) cannot decide on its own.
    by_title = [c for c in classes if title in c.titles]
    if len(by_title) == 1 and by_title[0] in free:
        return by_title[0]
    return by_ticker[0] if by_ticker else None


def _first_per_line(entries: Iterable[CompanySnapshotEntry]) -> tuple[CompanySnapshotEntry, ...]:
    """`entries` once per (cik, ticker, exchange), the first of each, in
    order: every distinct fetch is judged since #2291, so one unmatched line
    seen in several fetches is still reported once, as before."""
    first: dict[tuple[str, str, str], CompanySnapshotEntry] = {}
    for entry in entries:
        first.setdefault((entry.cik, entry.ticker, entry.exchange), entry)
    return tuple(first.values())


@dataclass(frozen=True)
class RenameChange:
    """One stored `symbol_changes` revision, as the master judges it (#3057).

    `held_by` are the `(security_id, exchange)` of every *other* security whose
    listing in force on the change's session was already the new ticker."""

    security_id: str
    old_symbol: str
    new_symbol: str
    process_date: date
    known_at: datetime
    held_by: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class RenameListing:
    """A listing row `derive_rename_listings` adds: the new ticker from the
    change's session, known when the evidence for it was."""

    security_id: str
    ticker: str
    exchange: str
    valid_from: date
    known_at: datetime


@dataclass(frozen=True)
class RenameRefusal:
    """A name change that adds no row, and why (`RENAME_*`)."""

    security_id: str
    old_symbol: str
    new_symbol: str
    reason: str


RENAME_OLD_NOT_CURRENT = "old_ticker_not_current"  # the class showed another ticker that day
RENAME_NO_EVIDENCE = "no_evidence"  # no ticker-file fetch or listing row shows the new ticker
RENAME_EXCHANGE_DIFFERS = "exchange_differs"  # the evidence is on another exchange
RENAME_HELD = "new_ticker_held"  # another security held the new ticker that day


def derive_rename_listings(
    listings: Iterable[Mapping[str, Any]],
    fetches: Iterable[CompanySnapshotEntry],
    renames: Iterable[RenameChange],
    *,
    ingested_at: datetime,
) -> tuple[tuple[RenameListing, ...], tuple[RenameRefusal, ...]]:
    """The new-ticker listing rows a name change implies (#3057). Pure.

    A cover page names a rename only when the filing carries its 12(b) block;
    Revvity's (PKI -> RVTY, 2023-05) and Expand Energy's (CHK -> EXE, 2024-10)
    10-Ks and 10-Qs carry none, so the class kept its old ticker for years
    and a ticker-keyed read saw no bars. A change adds a row when: the class's
    listing in force on the change's session (`process_date`, rolled to a
    session) shows the old ticker; no row of the class already shows the new
    ticker by then; the new ticker is evidenced, by a SEC ticker-file fetch
    (`fetches`) taken after the change was known or by a later listing row of
    the class; that evidence is on the old listing's exchange; and no other
    security held the new ticker there (`RenameChange.held_by`). The row
    starts on the change's session and is known at the evidence (never
    before the change was known), so a read before it sees the old ticker.
    A change that was not yet known at `ingested_at` is skipped. Each other
    case is returned as a `RenameRefusal`."""
    rows_by_id: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in listings:
        rows_by_id[row["security_id"]].append(row)
    seen_fetches: dict[tuple[str, str], list[CompanySnapshotEntry]] = defaultdict(list)
    for fetch in fetches:
        seen_fetches[(fetch.cik, fetch.ticker)].append(fetch)
    added: dict[tuple[str, str, str, date], RenameListing] = {}
    refused: list[RenameRefusal] = []
    for change in sorted(renames, key=lambda c: (c.security_id, c.process_date, c.new_symbol)):
        old, new, sid = change.old_symbol, change.new_symbol, change.security_id
        if old == new or change.known_at > ingested_at:
            continue
        start = _session_on_or_after(change.process_date)
        rows = rows_by_id.get(sid, [])
        if any(r["ticker"] == new and r["valid_from"] <= start for r in rows):
            continue  # a cover page or an earlier run already starts it
        in_force = [r for r in rows if r["valid_from"] <= start]
        current = max(in_force, key=lambda r: (r["valid_from"], r["known_at"]), default=None)
        if current is None or current["ticker"] != old:
            refused.append(RenameRefusal(sid, old, new, RENAME_OLD_NOT_CURRENT))
            continue
        evidence: list[tuple[datetime, str]] = [
            (fetch.fetched_at, fetch.exchange)
            for fetch in seen_fetches.get((security_cik(sid), new), ())
            if fetch.fetched_at >= change.known_at
        ]
        evidence += [(r["known_at"], r["exchange"]) for r in rows if r["ticker"] == new]
        if not evidence:
            refused.append(RenameRefusal(sid, old, new, RENAME_NO_EVIDENCE))
            continue
        on_exchange = [item for item in evidence if item[1] == current["exchange"]]
        if not on_exchange:
            refused.append(RenameRefusal(sid, old, new, RENAME_EXCHANGE_DIFFERS))
            continue
        if any(holder != sid for holder, _ex in change.held_by):  # on any exchange
            refused.append(RenameRefusal(sid, old, new, RENAME_HELD))
            continue
        known_at = max(min(at for at, _ in on_exchange), change.known_at)
        if known_at > ingested_at:
            continue
        key = (sid, new, current["exchange"], start)
        added[key] = RenameListing(sid, new, current["exchange"], start, known_at)
    return tuple(added.values()), tuple(refused)


_STORED_RENAMES_SQL = """
    SELECT security_id, old_symbol, new_symbol, process_date, known_at
    FROM (
        SELECT *, ROW_NUMBER() OVER (
            PARTITION BY security_id, source_action_id,
                CASE WHEN source_action_id = '' THEN old_symbol ELSE '' END,
                CASE WHEN source_action_id = '' THEN new_symbol ELSE '' END,
                CASE WHEN source_action_id = '' THEN process_date ELSE NULL END
            ORDER BY known_at DESC
        ) AS _rn
        FROM symbol_changes WHERE known_at <= ?
    ) WHERE _rn = 1
    ORDER BY security_id, process_date, new_symbol
"""


def stored_rename_changes(
    conn: duckdb.DuckDBPyConnection, at: datetime, ciks: Collection[str] | None = None
) -> tuple[RenameChange, ...]:
    """The store's `symbol_changes` known at `at` as `RenameChange`s (#3057),
    each with the other securities that held its new ticker on its session.
    `ciks` limits them to those CIKs' securities. None on a store without the
    table."""
    at = _validate_t(at)
    tables = {r[0] for r in conn.execute("SHOW TABLES").fetchall()}
    if "symbol_changes" not in tables:
        return ()
    changes = [
        row
        for row in conn.execute(_STORED_RENAMES_SQL, [at]).fetchall()
        if ciks is None or security_cik(row[0]) in ciks
    ]
    news = sorted({row[2] for row in changes})
    holders: dict[str, set[str]] = defaultdict(set)  # new ticker -> securities ever showing it
    if news:
        for sid, ticker in conn.execute(
            "SELECT DISTINCT security_id, ticker FROM listings "
            "WHERE known_at <= ? AND ticker IN (SELECT unnest(?))",
            [at, news],
        ).fetchall():
            holders[ticker].add(sid)
    latest = _latest_listing_rows(conn, at, {sid for ids in holders.values() for sid in ids})
    out: list[RenameChange] = []
    for sid, old, new, process_date, known_at in changes:
        start = _session_on_or_after(process_date)
        held = tuple(
            sorted(
                {
                    (other, held[1])
                    for other in holders.get(new, ())
                    if other != sid
                    and (held := latest_in_force(latest.get(other, ()), start)) is not None
                    and held[0] == new
                }
            )
        )
        out.append(RenameChange(sid, old, new, process_date, known_at, held))
    return tuple(out)


def _latest_listing_rows(
    conn: duckdb.DuckDBPyConnection, at: datetime, security_ids: Collection[str]
) -> dict[str, list[tuple[date, datetime, str, str]]]:
    """`(valid_from, known_at, ticker, exchange)` of each live listing row of `security_ids`
    known at `at`, by security."""
    out: dict[str, list[tuple[date, datetime, str, str]]] = defaultdict(list)
    if not security_ids:
        return out
    for sid, valid_from, known_at, ticker, exchange in conn.execute(
        "SELECT security_id, valid_from, known_at, ticker, exchange FROM listings "
        "WHERE known_at <= ? AND security_id IN (SELECT unnest(?)) "
        "QUALIFY NOT retracted AND row_number() OVER (PARTITION BY security_id, ticker, "
        "exchange, valid_from ORDER BY known_at DESC) = 1",
        [at, sorted(security_ids)],
    ).fetchall():
        out[sid].append((valid_from, known_at, ticker, exchange))
    return out


def latest_in_force(
    rows: Sequence[tuple[date, datetime, str, str]], session: date
) -> tuple[str, str] | None:
    """The `(ticker, exchange)` of the latest row starting on or before `session`."""
    in_force = [r for r in rows if r[0] <= session]
    if not in_force:
        return None
    *_, ticker, exchange = max(in_force, key=lambda r: (r[0], r[1]))
    return ticker, exchange


def _filing_index_for_cik(source: FilingSource, cik: str) -> list[FilingIndexEntry]:
    """Use a store-backed CIK query when the source offers one."""
    reader = getattr(source, "filing_index_for_cik", None)
    if callable(reader):
        return cast(list[FilingIndexEntry], reader(cik))
    return [entry for entry in source.filing_index() if entry.cik == cik]


def _filing_index_by_cik(
    source: FilingSource, ciks: Iterable[str]
) -> dict[str, list[FilingIndexEntry]]:
    """`_filing_index_for_cik` for each of `ciks`, keyed by CIK (#2927).

    A source with no CIK query has its full index read once for all of
    `ciks`, each CIK's entries in index order, never once per CIK."""
    wanted = set(ciks)
    reader = getattr(source, "filing_index_for_cik", None)
    if callable(reader):
        return {cik: cast(list[FilingIndexEntry], reader(cik)) for cik in sorted(wanted)}
    grouped: dict[str, list[FilingIndexEntry]] = {cik: [] for cik in sorted(wanted)}
    for entry in source.filing_index():
        if entry.cik in wanted:
            grouped[entry.cik].append(entry)
    return grouped


def _filing_index_for_forms(source: FilingSource, forms: Collection[str]) -> list[FilingIndexEntry]:
    """Use a store-backed cross-CIK form query when offered."""
    reader = getattr(source, "filing_index_for_forms", None)
    if callable(reader):
        return cast(list[FilingIndexEntry], reader(forms))
    return [entry for entry in source.filing_index() if entry.form in forms]


#: The ticker of a row that ends a class's span (#3363): a placeholder, which
#: holds nothing and "still ends the security's previous span"
#: (`adapters.alpaca_prices`), exactly as a cover page naming no ticker does.
SPLIT_OFF_END_TICKER = "N/A"


def _split_offs(builder: _Builder, delistings: Mapping[str, Sequence[DelistingFiling]]) -> None:
    """Tracking stock split off into another issuer (#3363, #3288 G6).

    When a class's ticker on an exchange is listed by a **different** CIK
    from a cover page (or filing) of its own, two shapes follow, and both
    are rules, not reviewed rows:

    1. *Stale relisting.* The old issuer's Form 25 ended the class, then a
       later cover page of the old issuer lists the same pair again, which
       the #820 rule read as new equity (a repair successor, with an 8-A12B
       in the window: Liberty Media's BATRA and BATRK on 2023-08-04). The
       other issuer's row starts on or before that page, so the old issuer's
       row is dropped, and with it a successor left with no row (its
       `securities` row, its `Succession`, its class titles and shown
       spans). Rows the other issuer starts later are not touched.
    2. *Dropped class.* The old issuer has no Form 25 on the exchange, the
       other issuer's row starts after the class's last listing row, and the
       old issuer has since filed a cover page that no longer shows the class
       (Liberty Media's LLYVA and LLYVK, 2025-12-16). The class's span ends
       where the other issuer's row starts: an end row (`SPLIT_OFF_END_TICKER`)
       on the class, `known_at` the later of the other issuer's row and that
       first page without the class. With no such page the old issuer may
       still list it, and nothing ends.

    Only rows of provenance `filing` count, on either side: a companies
    snapshot's first-seen date is not when a ticker changed hands.
    """
    successors = {s.security_id for s in builder.successions}
    drop: set[int] = set()
    for sid in successors:
        cik = security_cik(sid)
        for row in builder.class_rows.get(sid, ()):
            if row["provenance"] != "filing":
                continue
            pair_rows = builder.filed_pairs[(row["ticker"], row["exchange"])]
            # The session of the page that listed the pair again, not the row's
            # own start: a successor's row starts at its 8-A12B (#3362), before
            # that page.
            page_session = session_of(row["known_at"])
            held = [
                o["valid_from"]
                for o in pair_rows
                if security_cik(o["security_id"]) == cik
                and o["security_id"] not in successors
                and o["valid_from"] < row["valid_from"]
            ]
            # The other issuer took the pair after the old issuer last held it
            # (an unrelated holder years before is no split-off), on a fact
            # known by the old issuer's page (the instant: a later-known row never
            # deletes an earlier-known one).
            taken = bool(held) and any(
                security_cik(o["security_id"]) != cik
                and max(held) < o["valid_from"] <= page_session
                and o["known_at"] <= row["known_at"]
                for o in pair_rows
            )
            had_it = bool(held)
            if had_it and taken:
                drop.add(id(row))
    if drop:
        dropped = {r["security_id"] for r in builder.listings if id(r) in drop}
        builder.listings = [r for r in builder.listings if id(r) not in drop]
        for sid in dropped:
            builder.class_rows[sid] = [r for r in builder.class_rows[sid] if id(r) not in drop]
        for pair, rows in builder.filed_pairs.items():
            builder.filed_pairs[pair] = [r for r in rows if id(r) not in drop]
        gone = {sid for sid in dropped if not builder.class_rows[sid]}
        builder.securities = [r for r in builder.securities if r["security_id"] not in gone]
        builder.successions = [s for s in builder.successions if s.security_id not in gone]
        builder.shown = [s for s in builder.shown if s.security_id not in gone]
        builder.class_titles = {k: v for k, v in builder.class_titles.items() if k[0] not in gone}
        builder._listings_by_cik.clear()
        for r in builder.listings:
            builder._listings_by_cik[security_cik(r["security_id"])].append(r)

    last_shown: dict[str, datetime] = {}
    for span in builder.shown:
        last_shown[span.security_id] = max(
            span.last_at, last_shown.get(span.security_id, span.last_at)
        )
    for sid, shown_at in last_shown.items():
        rows = sorted(builder.class_rows[sid], key=lambda r: (r["valid_from"], r["known_at"]))
        if not rows:
            continue
        last = rows[-1]
        cik = security_cik(sid)
        if last["provenance"] != "filing" or any(
            f.exchange == last["exchange"] and session_of(f.accepted_at) >= last["valid_from"]
            for f in delistings.get(cik, ())
        ):
            continue
        later = [
            q
            for q in builder.filed_pairs[(last["ticker"], last["exchange"])]
            if security_cik(q["security_id"]) != cik
            and q["valid_from"] > last["valid_from"]
            and q["known_at"] > shown_at
        ]
        after = [at for at in builder.pages.get(cik, ()) if at > shown_at]
        if not later or not after:
            continue
        q = min(later, key=lambda r: (r["valid_from"], r["known_at"]))
        end = {
            "security_id": sid,
            "ticker": SPLIT_OFF_END_TICKER,
            "exchange": last["exchange"],
            "class_title": None,
            "valid_from": q["valid_from"],
        } | _row(max(q["known_at"], min(after)), builder.ingested_at, _EDGAR, "filing")
        builder.listings.append(end)
        builder.class_rows[sid].append(end)
        builder._listings_by_cik[cik].append(end)


def build_master(
    source: FilingSource,
    settings: Settings,
    *,
    ingested_at: datetime,
    earlier_fetches: Sequence[CompanySnapshotEntry] = (),
    renames: Sequence[RenameChange] = (),
    reviewed: Sequence[ReviewedListing] | None = None,
) -> MasterBuild:
    """`securities` and `listings` rows for every issuer CIK and benchmark.

    `reviewed` are the reviewed listing rows (`store.listing_reviews`, #3293;
    the packaged file when `None`): each is written as a `filing` listing
    known at its cited filing's acceptance, once the build holds its
    security and `ingested_at` has reached that acceptance.

    `renames` are the stored `symbol_changes` (`stored_rename_changes`,
    #3057): a change whose new ticker no cover page or fetch row starts by
    its date gets a `snapshot` listing row (`derive_rename_listings`).

    `earlier_fetches` are companies-snapshot entries from earlier runs
    (`stored_snapshot_fetches`, #2291): judged with `source`'s fetches in
    time order, so a run that sees only today's SEC ticker file still knows
    the ticker a class's snapshot span was written under. They never seed a
    benchmark.

    Pure apart from calling `source`. Raises `ValueError` if any record's
    `known_at` is later than `ingested_at` (spec: `known_at <= ingested_at`).
    """
    ingested_at = ensure_tz_aware_utc(ingested_at, field_name="ingested_at")
    issuer_forms = set(settings.master.issuer_forms)
    first: dict[str, FilingIndexEntry] = {}
    marks: dict[str, dict[str, list[datetime]]] = defaultdict(lambda: defaultdict(list))
    # #2927: each CIK's filename-route forms, grouped in this one pass (a
    # per-CIK filter of the ~15M-entry index was ~0.8 s x ~58k CIKs).
    filename_forms = (
        frozenset(settings.edgar.filename_listing_forms)
        if settings.edgar.filename_listings
        else frozenset()
    )
    filename_index: dict[str, list[FilingIndexEntry]] = defaultdict(list)
    for entry in source.filing_index():  # full history, never `since` (spec req 3)
        if entry.form in filename_forms:
            filename_index[entry.cik].append(entry)
        if entry.form in _MARKER_FORMS:
            marks[entry.cik][entry.form].append(entry.accepted_at)
        if entry.form not in issuer_forms:
            continue
        seen = first.get(entry.cik)
        order = (entry.accepted_at, entry.accession)
        if seen is None or order < (seen.accepted_at, seen.accession):
            first[entry.cik] = entry

    snapshot: dict[tuple[str, str, str], CompanySnapshotEntry] = {}
    fetches: dict[str, list[CompanySnapshotEntry]] = defaultdict(list)  # every fetch, per CIK
    current = source.companies_snapshot()
    for snap in current:  # earliest fetch wins per (cik, ticker, exchange): benchmarks
        key = (snap.cik, snap.ticker, snap.exchange)
        if key not in snapshot or snap.fetched_at < snapshot[key].fetched_at:
            snapshot[key] = snap
    # Every distinct fetch, this run's and earlier runs' (#2291), so a class
    # can change ticker and change back; a repeat of its ticker adds nothing.
    every = [*earlier_fetches, *current]
    distinct = {(e.cik, e.ticker, e.exchange, e.fetched_at): e for e in every}
    benchmarks = set(settings.benchmarks)
    by_cik: dict[str, list[CompanySnapshotEntry]] = defaultdict(list)
    for snap in sorted(distinct.values(), key=lambda e: (e.cik, e.fetched_at, e.ticker)):
        fetches[snap.cik].append(snap)
        if snap.ticker not in benchmarks:
            by_cik[snap.cik].append(snap)

    delistings: dict[str, list[DelistingFiling]] = defaultdict(list)
    for filing in source.delistings():  # full history, like the index
        delistings[filing.cik].append(filing)

    builder = _Builder(settings, ingested_at)
    filename_counts: dict[str, int] = defaultdict(int)
    filename_form25_accessions: list[str] = []
    filename_conflict_ciks: list[str] = []
    for cik in sorted(first):
        entry = first[cik]
        builder.security(primary_security_id(cik), cik, entry.company_name, entry.accepted_at)
        cik_marks = marks.get(cik, {})
        pages = source.cover_pages(cik)
        classes = builder.cover_pages(
            entry, pages, delistings.get(cik, ()), cik_marks, fetches.get(cik, ())
        )
        builder.snapshot(classes, by_cik.pop(cik, []))
        if settings.edgar.filename_listings:
            _filename_rows(
                builder,
                cik,
                classes,
                pages,
                source.filename_listings(cik),
                cik in getattr(source, "filename_incomplete_ciks", ()),
                filename_index.get(cik, ()),
                delistings.get(cik, ()),
                filename_form25_accessions,
                filename_counts,
                filename_conflict_ciks,
            )
    for entries in by_cik.values():  # snapshot names with no issuer filing
        builder.unmatched.extend(entries)

    missing: list[str] = []
    for ticker in settings.benchmarks:
        found = sorted(
            (e for e in snapshot.values() if e.ticker == ticker), key=lambda e: e.fetched_at
        )
        if found:
            builder.benchmark(found[0])
        else:
            missing.append(ticker)

    _split_offs(builder, delistings)

    # One walk of every listing, only when a name change is to be judged.
    rename_rows, rename_refusals = (
        derive_rename_listings(builder.listings, every, renames, ingested_at=ingested_at)
        if renames
        else ((), ())
    )
    for rename in rename_rows:
        builder.listing(
            rename.security_id,
            rename.ticker,
            rename.exchange,
            None,
            rename.valid_from,
            rename.known_at,
            provenance="snapshot",
        )

    reviewed_skipped = _reviewed_listings(
        builder, reviewed_listings() if reviewed is None else reviewed, ingested_at
    )
    listed = {row["security_id"] for row in builder.listings}
    return MasterBuild(
        securities=tuple(builder.securities),
        listings=tuple(builder.listings),
        unmatched_snapshot=_first_per_line(builder.unmatched),
        missing_benchmarks=tuple(missing),
        unlisted_securities=tuple(
            row["security_id"] for row in builder.securities if row["security_id"] not in listed
        ),
        successions=tuple(builder.successions),
        class_titles=tuple(builder.class_titles.values()),
        shown=tuple(builder.shown),
        filename_counts=dict(filename_counts),
        filename_form25_accessions=tuple(filename_form25_accessions),
        filename_enabled=settings.edgar.filename_listings,
        filename_conflict_ciks=tuple(filename_conflict_ciks),
        rename_refusals=rename_refusals,
        reviewed_skipped=reviewed_skipped,
    )


def _reviewed_listings(
    builder: _Builder, rows: Iterable[ReviewedListing], ingested_at: datetime
) -> tuple[tuple[str, str], ...]:
    """Write each reviewed row the build can hold; return the ones it cannot."""
    held = {row["security_id"] for row in builder.securities}
    skipped: list[tuple[str, str]] = []
    for review in rows:
        if review.known_at > ingested_at:
            skipped.append((review.entry, "not_yet_known"))
        elif review.security_id not in held:
            skipped.append((review.entry, "no_security"))
        elif not any(
            (row["security_id"], row["ticker"], row["exchange"], row["valid_from"]) == review.key
            for row in builder.cik_listings(security_cik(review.security_id))
        ):
            builder.listing(
                review.security_id,
                review.ticker,
                review.exchange,
                review.class_title,
                review.valid_from,
                review.known_at,
            )
    return tuple(skipped)


def build_chains(
    source: FilingSource,
    settings: Settings,
    master: MasterBuild,
    security_types: Mapping[str, str],
    *,
    ingested_at: datetime,
) -> ChainBuild:
    """`successor_chains` rows for the `master.chains` entries (#821).

    Pure apart from calling `source`. For each `<predecessor>-><successor>@
    <accession>` entry, a row is derived when three things are known at the
    run: the accession is in the filing index under the successor's CIK with
    form `8-K12B`, `8-K12B/A`, `8-K12G3` or `8-K12G3/A`; the successor has a
    `securities` row; and the successor's earliest-known listing row names the
    predecessor's last listing row's ticker and exchange (the earliest *known*
    such row, not necessarily the successor's first listing row: the code
    matches the earliest row carrying that ticker and exchange). `known_at` is
    the latest of those four stamps, never the config's edit or the run's clock,
    so a read before it sees two securities. An entry whose predecessor is
    classified `spac` (`security_types`, the latest classification per id)
    derives no row either, and each refusal is returned with its reason.
    Raises `ValueError` if a derived `known_at` is later than `ingested_at`.
    """
    ingested_at = ensure_tz_aware_utc(ingested_at, field_name="ingested_at")
    entries = parse_chains(settings.master.chains)
    if not entries:
        return ChainBuild((), ())
    index = {
        (entry.cik, entry.accession): entry
        for found in _filing_index_by_cik(
            source, {security_cik(successor) for _, successor, _ in entries}
        ).values()
        for entry in found
    }
    securities = {row["security_id"]: row for row in master.securities}
    listings: dict[str, list[Row]] = defaultdict(list)
    for row in master.listings:
        listings[row["security_id"]].append(row)
    chains: list[Chain] = []
    refusals: list[ChainRefusal] = []
    for predecessor_id, successor_id, accession in entries:
        evidence = index.get((security_cik(successor_id), accession))
        if evidence is None or evidence.form not in SUCCESSOR_EVIDENCE_FORMS:
            refusals.append(ChainRefusal(predecessor_id, successor_id, NO_EVIDENCE))
            continue
        security = securities.get(successor_id)
        if security is None:
            refusals.append(ChainRefusal(predecessor_id, successor_id, NO_SECURITY))
            continue
        predecessor_rows = listings.get(predecessor_id, [])
        successor_rows = listings.get(successor_id, [])
        if not predecessor_rows:
            refusals.append(ChainRefusal(predecessor_id, successor_id, NO_LISTING))
            continue
        last = max(predecessor_rows, key=lambda r: (r["valid_from"], r["known_at"]))
        matches = [
            row
            for row in successor_rows
            if row["ticker"] == last["ticker"] and row["exchange"] == last["exchange"]
        ]
        if not matches:
            refusals.append(ChainRefusal(predecessor_id, successor_id, NO_LISTING))
            continue
        if security_types.get(predecessor_id) == "spac":
            refusals.append(ChainRefusal(predecessor_id, successor_id, SPAC_PREDECESSOR))
            continue
        earliest = min(matches, key=lambda r: (r["known_at"], r["valid_from"]))
        known_at = max(
            evidence.accepted_at, security["known_at"], last["known_at"], earliest["known_at"]
        )
        if known_at > ingested_at:
            raise ValueError(
                f"{successor_id}: chain known_at {known_at.isoformat()} is after "
                f"ingested_at {ingested_at.isoformat()}"
            )
        chains.append(
            Chain(predecessor_id, successor_id, accession, evidence.form, known_at, ingested_at)
        )
    return ChainBuild(tuple(chains), tuple(refusals))


@dataclass(frozen=True)
class ChainCandidate:
    """A filer that looks like a 1:1 successor and is on no entry (#821):

    `successor_id` filed an 8-K12B or 8-K12G3 and its first listing row names
    a ticker and exchange another company's security last held `sessions`
    sessions before it. Named on the EDGAR run row under `chain_candidates`,
    so the owner sees the next reorganisation the day its listing row
    arrives. `sessions` is the gap; never above `master.chain_window_sessions`."""

    successor_id: str
    predecessor_id: str
    ticker: str
    exchange: str
    sessions: int

    def describe(self) -> str:
        return (
            f"{self.successor_id} <- {self.predecessor_id} "
            f"({self.ticker} {self.exchange}, {self.sessions} sessions)"
        )


def _sessions_between(start: date, end: date) -> int:
    """XNYS sessions strictly after `start` through `end` (0 when end <=
    start), counted on the configured calendar, never weekdays."""
    if end <= start:
        return 0
    days = all_sessions()
    return bisect_right(days, end) - bisect_right(days, start)


def _listing_ends(delistings: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], date]:
    """The last day each `(security_id, exchange)` is known to be listed: the
    greatest `effective_on` of any Form 25 that ended it (#821 candidates)."""
    ends: dict[tuple[str, str], date] = {}
    for row in delistings:
        key = (row["security_id"], row["exchange"])
        effective = row["effective_on"]
        if effective is not None and effective > ends.get(key, date.min):
            ends[key] = effective
    return ends


def chain_candidates(
    source: FilingSource,
    settings: Settings,
    master: MasterBuild,
    *,
    delistings: Iterable[Mapping[str, Any]] = (),
) -> tuple[ChainCandidate, ...]:
    """The 1:1 successor-CIK candidates on no `master.chains` entry (#821).

    Over the full-history index every EDGAR run scans (req 3), for each
    8-K12B or 8-K12G3 filer in `source.filing_index()` whose security is on
    no `master.chains` entry and not in `master.chains_dismissed`: its first
    listing row (`master.listings` for the CIK's securities, the earliest
    `valid_from`) names a ticker and exchange another company's security last
    listed within `master.chain_window_sessions` sessions before it. The
    other security's last listed day is the greatest of its own listing rows'
    `valid_from` under that pair at or before the candidate's first row (a
    later row, a predecessor still filing as a subsidiary, is ignored, #2939)
    and any Form 25 `effective_on` of
    `delistings` on that exchange; the nearest such other security is named.
    Pure apart from reading `source`. The spin-off pair, with no successor
    filing, is never a candidate."""
    filers = {item.cik for item in _filing_index_for_forms(source, SUCCESSOR_EVIDENCE_FORMS)}
    return _chain_candidates(
        filers, settings, master.securities, master.listings, delistings=delistings
    )


def _chain_candidates(
    filers: Collection[str],
    settings: Settings,
    securities: Iterable[Mapping[str, Any]],
    master_listings: Iterable[Mapping[str, Any]],
    *,
    delistings: Iterable[Mapping[str, Any]] = (),
) -> tuple[ChainCandidate, ...]:
    """`chain_candidates`' rule over given rows (pure): the successor-form
    filers, the securities and listings rows, and the Form 25 rows."""
    entries = parse_chains(settings.master.chains)
    taken = {successor for _, successor, _ in entries}
    dismissed = set(settings.master.chains_dismissed)
    window = settings.master.chain_window_sessions
    if not filers:
        return ()
    listings: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in master_listings:
        listings[row["security_id"]].append(row)
    ends = _listing_ends(delistings)
    # Every security's `valid_from` days per (ticker, exchange), so a
    # candidate's pair is looked up, not the whole universe scanned.
    by_pair: dict[tuple[str, str], list[tuple[str, list[date]]]] = defaultdict(list)
    for security_id, rows in listings.items():
        days: dict[tuple[str, str], list[date]] = defaultdict(list)
        for row in rows:
            days[(row["ticker"], row["exchange"])].append(row["valid_from"])
        for key, found in days.items():
            by_pair[key].append((security_id, sorted(found)))
    by_cik: dict[str, set[str]] = defaultdict(set)
    for row in securities:
        by_cik[row["cik"]].add(row["security_id"])
    candidates: list[ChainCandidate] = []
    for cik in sorted(filers):
        if cik in dismissed:
            continue
        rows = [row for sid in by_cik.get(cik, ()) for row in listings.get(sid, [])]
        if not rows:
            continue
        first = min(rows, key=lambda r: (r["valid_from"], r["known_at"]))
        successor_id = first["security_id"]
        if successor_id in taken or successor_id in dismissed:
            continue
        ticker, exchange = first["ticker"], first["exchange"]
        best: ChainCandidate | None = None
        for other_id, found in by_pair.get((ticker, exchange), ()):
            if security_cik(other_id) == cik:
                continue
            # The other security's last row at or before the candidate's
            # first one: a row after it (a predecessor that keeps filing as a
            # subsidiary, #2939) never hides the pair.
            cut = bisect_right(found, first["valid_from"])
            last = found[cut - 1] if cut else date.min
            end = max(last, ends.get((other_id, exchange), date.min))
            if end > first["valid_from"]:
                continue
            gap = _sessions_between(end, first["valid_from"])
            if gap > window:
                continue
            if best is None or gap < best.sessions:
                best = ChainCandidate(successor_id, other_id, ticker, exchange, gap)
        if best is not None:
            candidates.append(best)
    return tuple(sorted(candidates, key=lambda c: c.successor_id))


#: The `delistings` key an as-of read collapses on (`store.delistings`).
_DELISTING_KEY = ("security_id", "form", "class_title", "exchange", "filed_at")


def stored_chain_candidates(
    conn: duckdb.DuckDBPyConnection, settings: Settings, at: datetime
) -> tuple[ChainCandidate, ...]:
    """`chain_candidates` over the store, not an in-memory build (DP4d,
    #4050; the `cross` unit of data processing v2): the successor-form filers
    from `filing_index`, their live `securities` and `listings` rows as of
    ``at``, the live listings of every other security that holds one of
    their (ticker, exchange) pairs, and the Form 25 rows of all of them. The
    filers are every CIK with a successor-form row known at ``at``; the
    adapter's store-backed read also limits them to issuers and to
    `index_first_year`, which changes nothing here (a filer with no
    `securities` row is never a candidate) unless that year is raised. Each
    read is keyed to what the rule looks at, never the whole table. Over a
    store holding a build's rows it names what `chain_candidates` names for
    that build. A bare date raises `TypeError`, a naive datetime `ValueError`."""
    at = _validate_t(at)
    forms = sorted(SUCCESSOR_EVIDENCE_FORMS)
    filers = {
        cik
        for (cik,) in conn.execute(
            "SELECT DISTINCT cik FROM filing_index "
            "WHERE known_at <= ? AND list_contains(?::VARCHAR[], form)",
            [at, forms],
        ).fetchall()
    }
    if not filers:
        return ()
    own_ids = [
        sid
        for (sid,) in conn.execute(
            "SELECT DISTINCT security_id FROM securities "
            "WHERE known_at <= ? AND list_contains(?::VARCHAR[], cik) ORDER BY 1",
            [at, sorted(filers)],
        ).fetchall()
    ]
    securities = securities_as_of(conn, at, own_ids).to_dicts()
    own = _latest_as_of(conn, "listings", _LISTING_KEY, at, own_ids).to_dicts()
    pairs = sorted({f"{row['ticker']}\x1f{row['exchange']}" for row in own})
    mine = set(own_ids)
    other_ids = [
        sid
        for (sid,) in conn.execute(
            "SELECT DISTINCT security_id FROM listings WHERE known_at <= ? "
            "AND list_contains(?::VARCHAR[], ticker || chr(31) || exchange) ORDER BY 1",
            [at, pairs],
        ).fetchall()
        if sid not in mine
    ]
    others = _latest_as_of(conn, "listings", _LISTING_KEY, at, other_ids).to_dicts()
    # Own ids too: a filer can itself be another filer's predecessor.
    delisted = sorted({*own_ids, *other_ids})
    delistings = _latest_as_of(conn, "delistings", _DELISTING_KEY, at, delisted).to_dicts()
    return _chain_candidates(filers, settings, securities, [*own, *others], delistings=delistings)


def _filename_rows(
    builder: _Builder,
    cik: str,
    classes: Sequence[_Class],
    pages: Sequence[CoverPage],
    records: Sequence[FilenameListing],
    incomplete: bool,
    index: Sequence[FilingIndexEntry],
    delistings: Sequence[DelistingFiling],
    form25_accessions: list[str],
    counts: dict[str, int],
    conflicts: list[str],
) -> None:
    """Derive 10-K names first, then Form 25 names only as a last resort.

    Every ticker key is `normalize_ticker`'s (#2929: a Form 25 file name
    spells `avy25`, the cover page `AVY25`). A CIK whose readings name one
    ticker for two classes fails closed: no `filing_name` row, counted as
    `filename_conflicts` and listed in `conflicts`; the build goes on."""
    settings = builder.settings
    for record in records:
        if record.accepted_at > builder.ingested_at:
            raise ValueError(
                f"{record.accession}: accepted_at {record.accepted_at.isoformat()} "
                "is after ingested_at"
            )
    named_pages = [p for p in pages if p.listings]  # an empty cover page is no reading
    first_page = (
        min(named_pages, key=lambda p: (p.accepted_at, p.accession)) if named_pages else None
    )
    first_at = first_page.accepted_at if first_page is not None else None
    first_prefix = next(
        (
            r.ticker
            for r in records
            if first_page is not None and r.accession == first_page.accession
        ),
        None,
    )
    class_by_ticker = {
        normalize_ticker(ticker): cls.security_id for cls in classes for ticker, _ in cls.pairs
    }
    first_page_classes = {
        (normalize_ticker(row["ticker"]), row["exchange"]): row["security_id"]
        for row in builder.cik_listings(cik)  # #2927: this CIK's rows, not every row
        if first_page is not None
        and row["known_at"] == first_page.accepted_at
        and security_cik(row["security_id"]) == cik  # #1662: no other CIK's same-second row
    }
    cover_readings = (
        [
            IndependentReading(
                tuple(
                    ClassTicker(
                        item.ticker,
                        first_page_classes.get(
                            (normalize_ticker(item.ticker), item.exchange),
                            class_by_ticker.get(normalize_ticker(item.ticker), cik),
                        ),
                    )
                    for item in first_page.listings
                )
            )
        ]
        if first_page is not None
        else []
    )
    form25 = [r for r in records if r.form in {"25", "25-NSE"}]
    form25_accessions.extend(r.accession for r in form25)
    form25_readings = [
        IndependentReading(
            (ClassTicker(r.ticker, class_by_ticker.get(normalize_ticker(r.ticker), cik)),)
        )
        for r in form25
    ]
    forms = frozenset(settings.edgar.filename_listing_forms)
    since = settings.edgar.filename_listings_since
    annual_index = [
        item
        for item in index
        if item.form in forms
        and item.accepted_at.astimezone(_EXCHANGE_TZ).date() >= since
        and (first_at is None or item.accepted_at < first_at)
    ]
    annual = [
        r
        for r in records
        if r.form in forms
        and r.accepted_at.astimezone(_EXCHANGE_TZ).date() >= since
        and (first_at is None or r.accepted_at < first_at)
    ]
    counts["filename_10ks_read"] += len(annual_index)
    accessions = {r.accession for r in annual}
    counts["filename_no_instance"] += sum(item.accession not in accessions for item in annual_index)
    counts["filename_no_exchange"] += sum(r.exchange is None for r in annual)
    try:
        accepted = confirm_filename_listings(
            annual,
            cover_readings=cover_readings,
            form25_readings=form25_readings,
            first_cover_accepted_at=first_at,
            first_cover_prefix=first_prefix,
            primary_class_id=cik,
            refused=settings.edgar.filename_listings_refused,
            forms=forms,
        )
    except FilenameClassConflict:
        counts["filename_conflicts"] += 1
        conflicts.append(cik)
        return  # fail closed for this CIK: neither its 10-K nor its Form 25 names
    for result in accepted:
        record = result.filing
        counts[f"filename_{result.verdict}"] += 1
        if result.verdict.startswith("refused_"):
            continue
        if record.exchange is None:
            continue
        if incomplete and result.verdict == "single_reading":
            continue  # a partial answer proves no single reading (T184b)
        builder.listing(
            result.class_id or cik,
            normalize_ticker(record.ticker),
            record.exchange,
            None,
            session_of(record.accepted_at),
            record.accepted_at,
            provenance="filing_name",
        )
    if first_page_classes:
        read_classes = {  # #2927: `first_page_classes` holds only `cik`'s ids
            row["security_id"]
            for row in builder.cik_listings(cik)
            if row["provenance"] == "filing_name" and row["known_at"] < first_at
        }
        counts["filename_class_unread"] += len(set(first_page_classes.values()) - read_classes)
    for record in sorted(form25, key=lambda r: (r.accepted_at, r.accession)):
        if record.exchange is None or is_filename_listing_refused(
            cik, record.ticker, settings.edgar.filename_listings_refused
        ):
            continue
        filing = next((f for f in delistings if f.accession == record.accession), None)
        if filing is None:
            continue
        if not is_filename_symbol(record.ticker):
            counts["filename_refused_symbol"] += 1  # #2941: an exhibit name, not a symbol
            continue
        ticker = normalize_ticker(record.ticker)
        sid = class_by_ticker.get(ticker, cik)
        if any(
            r["security_id"] == sid
            and normalize_ticker(r["ticker"]) == ticker
            and r["valid_from"] <= session_of(record.accepted_at)
            and r["known_at"] <= record.accepted_at
            for r in builder.cik_listings(security_cik(sid))  # #2927: `sid`'s CIK only
        ):
            continue
        builder.listing(
            sid,
            ticker,
            record.exchange,
            None,
            first_session(settings),
            record.accepted_at,
            provenance="filing_name",
        )
        counts["filename_form25_rows"] += 1


#: The journal tables naming a security a window holds, each reaching its
#: open window: `orders` and `positions_daily` by their `run_id`, `adjustments`
#: by its `window_id`, and `lots` (which has none) by the books that have an
#: open window. `?` is the ids list, then the closing stop states. This is
#: `retract.py`'s `[traded]` test limited to open windows (the amendment's
#: "A held position" paragraph): an order in flight counts as held.
_HELD_SQL = """
    SELECT security_id FROM orders
        WHERE security_id IN (SELECT unnest(?)) AND run_id IN (
            SELECT run_id FROM paper_runs WHERE window_id IN (
                SELECT window_id FROM paper_windows WHERE window_id NOT IN (
                    SELECT window_id FROM paper_window_stops WHERE state IN (SELECT unnest(?)))))
    UNION SELECT security_id FROM positions_daily
        WHERE security_id IN (SELECT unnest(?)) AND run_id IN (
            SELECT run_id FROM paper_runs WHERE window_id IN (
                SELECT window_id FROM paper_windows WHERE window_id NOT IN (
                    SELECT window_id FROM paper_window_stops WHERE state IN (SELECT unnest(?)))))
    UNION SELECT security_id FROM adjustments
        WHERE security_id IN (SELECT unnest(?)) AND window_id IN (
            SELECT window_id FROM paper_windows WHERE window_id NOT IN (
                SELECT window_id FROM paper_window_stops WHERE state IN (SELECT unnest(?))))
    UNION SELECT security_id FROM lots
        WHERE security_id IN (SELECT unnest(?)) AND book_id IN (
            SELECT book_id FROM paper_windows WHERE window_id NOT IN (
                SELECT window_id FROM paper_window_stops WHERE state IN (SELECT unnest(?))))
"""


def stored_security_ids(conn: duckdb.DuckDBPyConnection, ids: Sequence[str]) -> frozenset[str]:
    """The ids among `ids` with a stored listing, bar or corporate action
    (`repair-resolution --security`, #3541)."""
    rows = conn.execute(
        "SELECT security_id FROM listings WHERE security_id IN (SELECT unnest($ids)) "
        "UNION SELECT security_id FROM prices_daily WHERE security_id IN (SELECT unnest($ids)) "
        "UNION SELECT security_id FROM corporate_actions "
        "WHERE security_id IN (SELECT unnest($ids))",
        {"ids": list(ids)},
    ).fetchall()
    return frozenset(str(sid) for (sid,) in rows)


def _held_ids(conn: duckdb.DuckDBPyConnection, ids: Sequence[str]) -> frozenset[str]:
    """The ids among `ids` an open paper window holds (#821): named by a
    journal order, adjustment, daily position or lot of a window with no
    `closed`/`abandoned` stop row. A store missing a journal table raises
    (`duckdb.CatalogException`): the gate never fails open."""
    wanted = sorted(set(ids))
    if not wanted:
        return frozenset()
    states = list(CLOSING_STOP_STATES)
    rows = conn.execute(
        _HELD_SQL,
        [wanted, states, wanted, states, wanted, states, wanted, states],
    ).fetchall()
    return frozenset(sid for (sid,) in rows if sid is not None)


@dataclass(frozen=True)
class ChainTally:
    """What `write_chains` did: live rows written, live rows moved (retracted
    and rewritten at a new stamp), rows inserted, and every refusal with its
    reason."""

    written: int
    moved: int
    inserted: int
    refusals: tuple[ChainRefusal, ...]

    def message(self) -> str:
        """The run row's chain clause; the refusals name each successor and
        its reason."""
        refused = "; ".join(item.describe() for item in self.refusals) or "none"
        return (
            f"; chains_written: {self.written}; chains_refused: {refused}; "
            f"chains_moved: {self.moved}"
        )


def _chain_same(stored: Mapping[str, Any], chain: Chain) -> bool:
    """Whether `stored` is the row `chain` derives: same evidence, same
    evidence stamp."""
    return bool(
        stored["predecessor_id"] == chain.predecessor_id
        and stored["evidence_accession"] == chain.evidence_accession
        and stored["evidence_form"] == chain.evidence_form
        and stored["known_at"] == chain.known_at
    )


#: The live chain of a successor (`schema.successor_chains`): its unretracted
#: row with the greatest `ingested_at`, unless a retraction was written after
#: it. A run writes a retraction and its replacement at one clock, so the
#: replacement is the latest row and the retraction supersedes every earlier
#: revision.
_LIVE_CHAIN_SQL = """
    SELECT * FROM successor_chains c
    WHERE successor_id = ? AND NOT retracted
      AND NOT EXISTS (
          SELECT 1 FROM successor_chains n
          WHERE n.successor_id = c.successor_id AND n.ingested_at > c.ingested_at
      )
"""


def write_chains(
    conn: duckdb.DuckDBPyConnection,
    build: MasterBuild,
    now: datetime,
    *,
    unjudged: Collection[str] = frozenset(),
    skipped: Collection[str] = frozenset(),
) -> ChainTally:
    """Write the `successor_chains` rows `build` derives (#821).

    An entry whose predecessor an open paper window holds is refused `held`,
    and one whose predecessor or successor CIK this run did not judge
    (`unjudged`), or whose security it skipped as restamp-refused (`skipped`),
    is refused `unjudged` -- a transient fetch failure must not move a chain.
    Both write nothing. A successor with no live chain gets the derived row
    at its evidence stamp, counted under `chains_written`. A live chain the
    entry derives unchanged (same predecessor, evidence and stamp) writes
    nothing. Any other live chain -- a stamp earlier, later or the same, or
    other evidence -- is retracted at `now` (the run's clock, #859;
    `withdrawn_known_at` its stamp) and the derived row written beside it at
    its evidence stamp, counted under `chains_moved`: the newer revision
    supersedes every earlier one (`schema.successor_chains`)."""
    from tradepartner.store.retraction import retraction  # cycle: it imports this module

    held = _held_ids(conn, [chain.predecessor_id for chain in build.chains])
    refusals: list[ChainRefusal] = list(build.chain_refusals)
    written = 0
    moved = 0
    inserted = 0
    for chain in build.chains:
        if (
            chain.predecessor_id in held
            or chain.predecessor_id in skipped
            or chain.successor_id in skipped
            or security_cik(chain.predecessor_id) in unjudged
            or security_cik(chain.successor_id) in unjudged
        ):
            reason = HELD_PREDECESSOR if chain.predecessor_id in held else UNJUDGED
            refusals.append(ChainRefusal(chain.predecessor_id, chain.successor_id, reason))
            continue
        cursor = conn.execute(_LIVE_CHAIN_SQL, [chain.successor_id])
        names = [column[0] for column in cursor.description]
        stored = [dict(zip(names, values, strict=True)) for values in cursor.fetchall()]
        if len(stored) > 1:  # two unretracted rows at one clock: never written
            raise RuntimeError(f"successor_chains holds {len(stored)} live rows for {chain}")
        live = stored[0] if stored else None
        if live is not None and _chain_same(live, chain):
            continue
        if live is not None and now <= live["ingested_at"]:
            # The newest write is the live chain: an older clock would leave
            # the superseded row live (`schema.successor_chains`).
            raise ValueError(
                f"chain run clock {now.isoformat()} is not after the live row's "
                f"ingested_at {live['ingested_at'].isoformat()} for {chain.successor_id}"
            )
        if live is not None:
            withdrawn = retraction(live, now)
            withdrawn["withdrawn_known_at"] = live["known_at"]
            insert_row(conn, "successor_chains", withdrawn)
            inserted += 1
            moved += 1
        else:
            written += 1
        insert_row(conn, "successor_chains", chain.row() | {"ingested_at": now})
        inserted += 1
    return ChainTally(written, moved, inserted, tuple(refusals))


def write_master(
    conn: duckdb.DuckDBPyConnection,
    build: MasterBuild,
    *,
    now: datetime | None = None,
    unjudged: Collection[str] = frozenset(),
    skipped: Collection[str] = frozenset(),
) -> int:
    """Insert every row of `build`; return the number inserted.

    `securities` and `listings` insert as derived. `chains` go through
    `write_chains` with the run clock `now` (default: the derived rows'
    `ingested_at`), so a held, unjudged or skipped entry writes nothing and a
    moved chain is retracted at `now`, as ingestion's chain path does.
    Dedupe of an unchanged re-run belongs to ingest (T16); a duplicate row
    here trips the table's `UNIQUE` constraint.
    """
    for row in build.securities:
        insert_row(conn, "securities", row)
    for row in build.listings:
        insert_row(conn, "listings", row)
    inserted = len(build.securities) + len(build.listings)
    if build.chains:
        clock = now if now is not None else max(chain.ingested_at for chain in build.chains)
        inserted += write_chains(conn, build, clock, unjudged=unjudged, skipped=skipped).inserted
    return inserted


def newest_listing_stamp(conn: duckdb.DuckDBPyConnection) -> datetime | None:
    """The newest `listings.ingested_at` the connection sees, None on an empty table.
    The price run records it as its master watermark (#4153, `ingest._master_seen`)."""
    row = conn.execute("SELECT max(ingested_at) FROM listings").fetchone()
    if row is None or row[0] is None:
        return None
    return ensure_tz_aware_utc(row[0], field_name="ingested_at")


def securities_as_of(
    conn: duckdb.DuckDBPyConnection,
    t: datetime,
    security_ids: Sequence[str] | None = None,
) -> pl.DataFrame:
    """`securities` rows known by `t`, latest revision per `security_id`,
    sorted by `security_id`. A bare date raises `TypeError`, a naive
    datetime `ValueError` (same rules as `store.asof`)."""
    return _latest_as_of(conn, "securities", ("security_id",), _validate_t(t), security_ids)


#: The `listings` provenances a companies-snapshot fetch writes (#2291).
_SNAPSHOT_PROVENANCES = ("snapshot", "snapshot_static")

#: The CIK of a `security_id` in SQL, as `security_cik` reads it: the id
#: before its `:` class or `@` successor separator.
_SQL_SECURITY_CIK = "regexp_extract(security_id, '^[^:@]*')"

#: Per stored EDGAR snapshot row known by `?`: its key's earliest `known_at`
#: (the fetch that wrote it) while its latest revision is not retracted.
#: `{cik_filter}` is empty or keeps only the CIKs bound next (DP4d, #4050).
_STORED_FETCHES_SQL = f"""
    SELECT security_id, ticker, exchange, min(known_at) AS fetched_at
    FROM listings
    WHERE source = '{_EDGAR}'
      AND provenance IN {_SNAPSHOT_PROVENANCES}
      AND known_at <= ?
      {{cik_filter}}
    GROUP BY security_id, ticker, exchange, valid_from
    HAVING NOT arg_max(retracted, known_at)
    ORDER BY fetched_at, security_id, ticker, exchange
"""


def _cik_filter(ciks: Collection[str] | None, params: list[object], column: str) -> str:
    """`""` for every CIK (`None`), else a clause keeping ``column`` in
    ``ciks``, its value appended to ``params`` (an empty set keeps none)."""
    if ciks is None:
        return ""
    params.append(sorted(ciks))
    return f"AND list_contains(?::VARCHAR[], {column})"


def stored_snapshot_fetches(
    conn: duckdb.DuckDBPyConnection,
    at: datetime,
    ciks: Collection[str] | None = None,
) -> tuple[CompanySnapshotEntry, ...]:
    """The companies-snapshot fetches the store's live EDGAR `snapshot` and
    `snapshot_static` listings record, known at `at` (#2291): one entry per
    row key, its CIK the row's (`security_cik`), fetched at the key's
    earliest `known_at`. Each nightly run fetches only the current SEC
    ticker file; `build_master(earlier_fetches=...)` judges these with it,
    so a renamed class is matched against the ticker its span was written
    under. A retracted key is no fetch; a config benchmark row is not EDGAR's.
    The entries carry no name: a benchmark is never seeded from them.
    ``ciks``, when given, keeps only those CIKs' entries, filtered in SQL so
    the read is keyed (DP4d, #4050): it equals the full read filtered by
    entry CIK. A bare date raises `TypeError`, a naive datetime `ValueError`."""
    at = _validate_t(at)
    params: list[object] = [at]
    sql = _STORED_FETCHES_SQL.format(cik_filter=_cik_filter(ciks, params, _SQL_SECURITY_CIK))
    return tuple(
        CompanySnapshotEntry(security_cik(security_id), "", ticker, exchange, fetched_at)
        for security_id, ticker, exchange, fetched_at in conn.execute(sql, params).fetchall()
    )


def stored_snapshot_history(
    conn: duckdb.DuckDBPyConnection,
    at: datetime,
    ciks: Collection[str] | None = None,
) -> tuple[CompanySnapshotEntry, ...]:
    """Return observed SEC tickers, including first sightings awaiting confirmation.

    ``ciks``, when given, keeps only those CIKs' entries, filtered in SQL on
    both reads (DP4d, #4050), so a batch reads its own CIKs' history and
    never every row; the result equals the full read filtered by CIK."""
    at = _validate_t(at)
    listed = stored_snapshot_fetches(conn, at, ciks)
    params: list[object] = [at]
    cik_filter = _cik_filter(ciks, params, "cik")
    sightings = (
        CompanySnapshotEntry(cik, "", ticker, exchange, fetched_at)
        for cik, ticker, exchange, fetched_at in conn.execute(
            "SELECT cik, ticker, exchange, known_at FROM snapshot_sightings "
            f"WHERE known_at <= ? {cik_filter} ORDER BY known_at, cik, ticker",
            params,
        ).fetchall()
    )
    distinct = {(e.cik, e.ticker, e.exchange, e.fetched_at): e for e in (*listed, *sightings)}
    return tuple(sorted(distinct.values(), key=lambda e: (e.fetched_at, e.cik, e.ticker)))


def record_snapshot_sightings(
    conn: duckdb.DuckDBPyConnection,
    entries: Sequence[CompanySnapshotEntry],
    ingested_at: datetime,
    current_listings: Sequence[dict[str, Any]] = (),
) -> None:
    """Persist changed tickers awaiting confirmation, not the full SEC file."""
    ingested_at = ensure_tz_aware_utc(ingested_at, field_name="ingested_at")
    current: dict[str, dict[str, tuple[date, datetime, str]]] = defaultdict(dict)
    for row in current_listings:
        cik = security_cik(row["security_id"])
        security_id = row["security_id"]
        version = (row["valid_from"], row["known_at"], row["ticker"])
        if security_id not in current[cik] or version[:2] > current[cik][security_id][:2]:
            current[cik][security_id] = version
    latest_sighting = dict(
        conn.execute("SELECT cik, MAX(known_at) FROM snapshot_sightings GROUP BY cik").fetchall()
    )
    for entry in entries:
        if entry.fetched_at > ingested_at:
            raise ValueError("snapshot fetched_at is later than ingested_at")
        matching = [
            version for version in current.get(entry.cik, {}).values() if version[2] == entry.ticker
        ]
        if matching and latest_sighting.get(entry.cik, matching[0][1]) <= max(
            version[1] for version in matching
        ):
            continue
        conn.execute(
            "INSERT INTO snapshot_sightings VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            [entry.cik, entry.ticker, entry.exchange, entry.fetched_at, ingested_at],
        )
