"""Pure parsers over raw EDGAR payloads (spec req 6, plan T11).

`edgar_raw` fetches; this module turns what it returned into the records
`adapters.filings` defines. Nothing here touches the network: every
function takes the payload (parsed JSON, text or bytes) and returns
records, so the tests run on T3's recordings.

**`known_at` per the master table.** Every filing record carries the SEC
acceptance instant, from one of two sources:

- the submissions payload's `acceptanceDateTime` (UTC), via
  `acceptance_times`, which also reads the older paged files;
- the SGML header's `ACCEPTANCE-DATETIME`, which is **Eastern time** with no
  zone, converted here with the `America/New_York` rules (EST or EDT).

A filing **date** is never turned into an acceptance time. The index dates
a filing accepted after 17:30 ET on the next business day (Apple's 10-Q
accepted 18:03 ET on 2024-02-01 is dated 2024-02-02), and a company-facts
entry's `filed` is a date too. A record whose accession has no known
acceptance time is returned in `unstamped`, never guessed; ingest fetches
the submissions for that CIK or reports the gap. Snapshot records
(`company_tickers`) carry the caller's fetch time.

**Exchanges** are normalized by `normalize_exchange` to the codes config
uses (`NYSE`, `NASDAQ`, `NYSE_AMERICAN`), plus codes for other venues
(`NYSE_ARCA`, `NYSE_CHICAGO`, `NASDAQ_PHLX`, ...) and an upper-case slug for
anything unknown, so a cover page's
`SecurityExchangeName`, the tickers snapshot's `Nasdaq` and a Form 25's
"Nasdaq Stock Market LLC" agree. Names are matched exactly, never by
substring: a delisting from NYSE Chicago must not end an NYSE listing.

**Cover pages** are parsed with `edgartools`' inline-XBRL extractor (spec:
`edgartools` only for cover-page iXBRL), which resolves each fact's context
and class dimension and applies the iXBRL transforms (so "Nasdaq Stock
Market LLC" with `ixt-sec:exchnameen` reads as `NASDAQ`). A registered class
with `NoTradingSymbolFlag` (Apple's and Alphabet's notes) has no ticker and
is not a listing. `EntityCommonStockSharesOutstanding` facts come back per
class member (`us-gaap:CommonClassAMember`), or with `class_member = ""`
when undimensioned: the company-facts API drops dimensioned facts, so a
dual-class filer's per-class shares exist only here.

Fact names are the XBRL concept's local name
(`EntityCommonStockSharesOutstanding`); mapping them to the store's
`fact_name` is ingest's job (T16).
"""

from __future__ import annotations

import functools
import html
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Protocol
from zoneinfo import ZoneInfo

import lxml.etree  # type: ignore[import-untyped]
import lxml.html  # type: ignore[import-untyped]

from tradepartner.adapters.filings import (
    CompanySnapshotEntry,
    CoverListing,
    CoverPage,
    DelistingFiling,
    FactRecord,
    FilingHeader,
    FilingIndexEntry,
    StatementFactRecord,
)
from tradepartner.timeutil import ensure_tz_aware_utc

_EASTERN = ZoneInfo("America/New_York")
_DELISTING_FORMS = frozenset({"25", "25-NSE"})
_SHARES_CONCEPT = "EntityCommonStockSharesOutstanding"
_CLASS_AXIS = "us-gaap:StatementClassOfStockAxis"
#: The other us-gaap axis filers put a cover class on (Fifth Third, #1651):
#: read as a class axis only under `edgar.cover_split_contexts`.
_CAPITAL_UNITS_AXIS = "us-gaap:CapitalUnitsByClassAxis"
#: NiSource's 2021 cover tags common and preferred stock on this axis while
#: its equity units use CapitalUnitsByClassAxis (#1675).
_EQUITY_COMPONENTS_AXIS = "us-gaap:StatementEquityComponentsAxis"
#: The DEI taxonomy's "this class on this exchange" axis (#1541): its member
#: is an ISO MIC (`exch:XNGS`). Read as a listing axis only under
#: `edgar.exchange_axis_listings`; a grouping key, never the exchange's source.
_EXCHANGE_AXIS = "dei:EntityListingsExchangeAxis"
#: Where a title's head instrument phrase ends (#1682 T193): the first `,`,
#: `(` or `;`, a joining `and` or `with`, or a clause that names what the
#: instrument carries or represents ("Common Stock, $0.01 par value, and
#: associated Preferred Stock Purchase Rights", "Common Stock and Preferred
#: Share Purchase Rights", "American Depositary Shares, each representing ...").
_TITLE_HEAD_END = re.compile(
    r"[,(;]|\s(?:and|with|including|together with|each representing|representing"
    r"|attached|included)\s",
    re.IGNORECASE,
)
#: A head instrument the split-context join never carries a symbol or
#: exchange onto (#1682 T193, #1675): debt (notes, debentures, bonds, ETNs,
#: debt securities), an equity or purchase-contract unit (NiSource's "Series
#: A Corporate Units", "Tangible Equity Units"), a unit of several
#: instruments (a SPAC's "Units, each consisting of ...", "Units comprised
#: of ..."), a warrant or a right. A limited partnership's "Common Units" is
#: equity and is not matched. Every alternative is a fixed word sequence, so
#: the match is linear in the title's length.
_UNJOINED_HEAD = re.compile(
    r"^\s*(?:each\s+)?units?\b"
    r"|\b(?:notes?|debentures?|bonds?|etns?|debt securities"
    r"|(?:corporate|equity|tangible equity|purchase contract|stock purchase|income"
    r"|premium income|prides)\s+units?"
    r"|warrants?|rights?)\b",
    re.IGNORECASE,
)


#: After a joining `and`/`with`: a second instrument that is a warrant or a unit.
_JOINED_WARRANT_OR_UNIT = re.compile(r"\b(?:warrants?|units?)\b", re.IGNORECASE)


def joinable_title(title: str) -> bool:
    """Whether the split-context join (`edgar.cover_split_contexts`) may
    carry a symbol or exchange from a sibling context onto a class titled
    `title` (#1682 T193). `False` when the title's head instrument phrase
    (cut at the first `,`, `(`, `;`, joining `and`/`with` or carried-clause
    word) names debt, an equity or purchase-contract unit, a bare unit of
    several instruments, a warrant or a right, or when a joining `and`/`with`
    adds a warrant or unit to the share: such a class is read one
    context at a time, as with the switch off, so the join never puts
    another class's ticker on it. Pure."""
    cut = _TITLE_HEAD_END.search(title)
    head = title if cut is None else title[: cut.start()]
    if _UNJOINED_HEAD.search(head) is not None:
        return False
    # A joining `and`/`with` names a second instrument: a rights clause stays
    # joinable, a warrant or unit beside the share ("Common Stock and
    # Warrants", a SPAC's "One share ... and one-half of one warrant") never.
    if cut is None or cut.group().strip().lower() not in ("and", "with"):
        return True
    return _JOINED_WARRANT_OR_UNIT.search(title, cut.end()) is None


_CIK_SCHEME = "http://www.sec.gov/CIK"
_CIK_CONCEPT = "EntityCentralIndexKey"
_COVER_CONCEPTS = frozenset(
    {"Security12bTitle", "TradingSymbol", "SecurityExchangeName", _SHARES_CONCEPT}
)


def _fail_closed[**P, R](parse: Callable[P, R]) -> Callable[P, R]:
    """Re-raise a malformed payload's `KeyError`, `IndexError`, `TypeError`,
    `AttributeError`, `decimal.InvalidOperation`, `OverflowError`,
    `RecursionError` (#3822) or XML/HTML parse error as
    `ValueError`, so every parser fails
    with one exception type and never returns a partial record."""

    @functools.wraps(parse)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return parse(*args, **kwargs)
        except (
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            InvalidOperation,
            ET.ParseError,
            lxml.etree.LxmlError,
            OverflowError,
            RecursionError,
        ) as error:
            raise ValueError(f"{parse.__name__}: malformed payload: {error!r}") from error

    return wrapper


def _cik(value: object) -> str:
    return f"{int(str(value)):010d}"


def normalize_class_member(raw: str) -> str:
    """A class-axis dimension value with any `prefix:` and a trailing
    `Member` dropped, so `us-gaap:CommonClassAMember` (cover-page iXBRL) and
    `CommonClassA` (an FSN `dim.segments` member, whose namespace and
    `Member` are already stripped) are one name. Pure; `""` stays `""`."""
    value = raw.split(":", 1)[-1] if ":" in raw else raw
    return value.removesuffix("Member")


def _trading_symbol(raw: str) -> str:
    """Remove surrounding quote characters from a DEI trading symbol."""
    return raw.strip().strip("\"'")


def _parse_utc(text: str) -> datetime:
    return ensure_tz_aware_utc(
        datetime.fromisoformat(text.replace("Z", "+00:00")), field_name="acceptanceDateTime"
    )


# --- exchanges -----------------------------------------------------------

#: Exact names (upper case, punctuation dropped) of the venues config
#: names, as the dei `SecurityExchangeName` codes, the tickers snapshot and
#: Form 25 notices spell them. Exact, not substring: "NYSE National" or
#: "Nasdaq PHLX" is another venue, not NYSE or Nasdaq.
_EXCHANGES: dict[str, str] = {
    name: code
    for code, names in {
        "NYSE": (
            "NYSE",
            "NEW YORK STOCK EXCHANGE",
            "NEW YORK STOCK EXCHANGE LLC",
            "NEW YORK STOCK EXCHANGE INC",
        ),
        "NASDAQ": (
            "NASDAQ",
            "NASDAQ STOCK MARKET",
            "NASDAQ STOCK MARKET LLC",
            "THE NASDAQ STOCK MARKET LLC",
        ),
        "NYSE_AMERICAN": (
            "NYSEAMER",
            "NYSE AMERICAN",
            "NYSE AMERICAN LLC",
            "NYSE MKT",
            "NYSE MKT LLC",
            "NYSEMKT",
            "NYSE AMEX",
            "NYSE AMEX LLC",
            "AMEX",
            "AMERICAN STOCK EXCHANGE",
            "AMERICAN STOCK EXCHANGE LLC",
            "NYSE ALTERNEXT US",
            "NYSE ALTERNEXT US LLC",
        ),
        "NYSE_ARCA": ("NYSEARCA", "NYSE ARCA", "NYSE ARCA INC", "NYSE ARCA LLC"),
        "CBOE_BZX": (
            "CBOEBZX",
            "BZX",
            "CBOE BZX EXCHANGE",
            "CBOE BZX EXCHANGE INC",
            "BATS",
            "BATS BZX EXCHANGE INC",
        ),
        "NYSE_CHICAGO": ("CHX", "NYSE CHICAGO", "NYSE CHICAGO INC", "CHICAGO STOCK EXCHANGE INC"),
        "NYSE_NATIONAL": ("NYSENAT", "NYSE NATIONAL", "NYSE NATIONAL INC"),
        "NASDAQ_BX": ("BX", "NASDAQ BX INC", "NASDAQ OMX BX INC"),
        "NASDAQ_PHLX": ("PHLX", "NASDAQ PHLX LLC", "NASDAQ OMX PHLX LLC"),
        "CBOE": ("CBOE",),
        "OTC": ("OTC",),
    }.items()
    for name in names
}


_EXCHANGE_CODES = frozenset(_EXCHANGES.values())

#: The ISO MICs of the venues `_EXCHANGES` names, as the exchange axis's
#: members spell them (`exch:XNGS`, FSN `XNGS`), to the same codes (#1541).
#: Used only to count a member that names another exchange than its
#: context's `SecurityExchangeName` (`exchange_axis_mismatch`); a member not
#: listed here (a filer's own `NewYorkStockExchange`) names nothing and is
#: never counted. Nasdaq's three tiers and its operating MIC are one code.
_MIC_EXCHANGES: dict[str, str] = {
    "XNYS": "NYSE",
    "XNAS": "NASDAQ",
    "XNGS": "NASDAQ",
    "XNMS": "NASDAQ",
    "XNCM": "NASDAQ",
    "XASE": "NYSE_AMERICAN",
    "ARCX": "NYSE_ARCA",
    "BATS": "CBOE_BZX",
    "XCHI": "NYSE_CHICAGO",
    "XCIS": "NYSE_NATIONAL",
    "XBOS": "NASDAQ_BX",
    "XPHL": "NASDAQ_PHLX",
    "XCBO": "CBOE",
}


def _exchange_axis_mismatch(member: str, exchange: str) -> bool:
    """Whether an exchange-axis `member` (`exch:XNGS` or FSN's `XNGS`) is a
    known MIC naming another venue than the normalized `exchange` (#1541,
    spec open question 1: counted, and the value wins)."""
    venue = _MIC_EXCHANGES.get(member.rsplit(":", 1)[-1].strip().upper())
    # A value outside the exact-name table (its slug) names no known venue
    # either, so it is not judged against the member.
    return venue is not None and exchange in _EXCHANGE_CODES and venue != exchange


def _exchange_key(raw: str) -> str:
    """`raw` as `_EXCHANGES` keys it: upper case, `.`/`,` dropped, spaces
    collapsed ("Cboe BZX Exchange, Inc." -> `CBOE BZX EXCHANGE INC`)."""
    return " ".join(re.sub(r"[.,]", " ", raw.upper()).split())


def _registered_exchange(raw: str) -> str | None:
    """The code of the venue `_EXCHANGES` names exactly as `raw`, or `None`
    for any other name (never a slug)."""
    return _EXCHANGES.get(_exchange_key(raw))


def normalize_exchange(raw: str) -> str:
    """The exchange code config uses for `raw`, from an exact-name table;
    any other name becomes its upper-case slug ("Nasdaq Global Select
    Market" -> `NASDAQ_GLOBAL_SELECT_MARKET`), which matches no listing, so
    ingest should report codes outside the table."""
    return _registered_exchange(raw) or re.sub(r"[^A-Z0-9]+", "_", _exchange_key(raw)).strip("_")


# --- submissions and the filing index -------------------------------------


def _filing_columns(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """The column lists of a submissions payload or of one older page."""
    filings = payload.get("filings")
    if isinstance(filings, Mapping):
        recent = filings["recent"]
        if not isinstance(recent, Mapping):
            raise ValueError("submissions payload: filings.recent is not an object")
        return recent
    return payload


@_fail_closed
def acceptance_times(*payloads: Mapping[str, Any]) -> dict[str, datetime]:
    """Accession -> acceptance instant (UTC) from submissions payloads and
    their older pages (`submissions_page`), in any mix. A row with a blank
    `acceptanceDateTime` is skipped rather than stamped, so one malformed row
    does not abort the whole payload; its accession simply stays unstamped
    for the caller, as a row with no entry at all already does."""
    times: dict[str, datetime] = {}
    for payload in payloads:
        columns = _filing_columns(payload)
        for accession, stamp in zip(
            columns["accessionNumber"], columns["acceptanceDateTime"], strict=True
        ):
            if not stamp:
                continue
            times[accession] = _parse_utc(stamp)
    return times


@_fail_closed
def parse_submissions(
    payload: Mapping[str, Any], pages: Sequence[Mapping[str, Any]] = ()
) -> list[FilingIndexEntry]:
    """Every filing in a submissions payload and its older pages, as index
    entries with exact acceptance times, sorted by acceptance."""
    cik = _cik(payload["cik"])
    name = str(payload["name"])
    entries: list[FilingIndexEntry] = []
    for part in (payload, *pages):
        columns = _filing_columns(part)
        for form, accession, stamp in zip(
            columns["form"], columns["accessionNumber"], columns["acceptanceDateTime"], strict=True
        ):
            entries.append(FilingIndexEntry(cik, name, form, accession, _parse_utc(stamp)))
    return sorted(entries, key=lambda e: (e.accepted_at, e.accession))


@dataclass(frozen=True, slots=True)  # #2616: millions per run, so no per-row __dict__
class UnstampedFiling:
    """An index row whose acceptance time is unknown: reported, not stamped."""

    cik: str
    company_name: str
    form: str
    accession: str
    filed_on: date
    #: 0-based position among the data rows of its source index file (#2813);
    #: not part of identity, so a row read twice de-duplicates.
    list_position: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class FilingIndexParse:
    entries: tuple[FilingIndexEntry, ...]
    unstamped: tuple[UnstampedFiling, ...]


_INDEX_ROW = re.compile(
    r"^(?P<form>\S(?:.*?\S)?)\s{2,}(?P<name>\S.*?)\s+(?P<cik>\d+)\s+"
    r"(?P<filed>\d{4}-\d{2}-\d{2})\s+edgar/data/\d+/(?P<accession>\d{10}-\d{2}-\d{6})\.txt\s*$"
)
# A row whose company-name column is blank (EDGAR has such rows, e.g. a 1997 SC 13D). Tried
# only when `_INDEX_ROW` fails, so a one-character form can never absorb the name. The form
# is capped at 16 characters (the form column is 17 wide, the name column 62) and the gap
# must be at least 40 spaces, so a form and a name separated by one space, whatever the form
# length, never pass as a long form with a blank name (#358).
_INDEX_ROW_BLANK_NAME = re.compile(
    r"^(?P<form>\S(?:.{0,14}\S)?)\s{40,}(?P<cik>\d+)\s+"
    r"(?P<filed>\d{4}-\d{2}-\d{2})\s+edgar/data/\d+/(?P<accession>\d{10}-\d{2}-\d{6})\.txt\s*$"
)


@_fail_closed
def parse_filing_index(text: str, acceptance: Mapping[str, datetime]) -> FilingIndexParse:
    """Rows of a quarterly `form.idx`, stamped from `acceptance`
    (`acceptance_times`); rows with no acceptance time go to `unstamped`.
    A data row (one naming `edgar/data/`) that does not parse raises. A row whose
    company-name column is blank (EDGAR has such rows, e.g. a 1997 SC 13D) parses with
    an empty name (#358)."""
    entries: list[FilingIndexEntry] = []
    unstamped: list[UnstampedFiling] = []
    position = -1
    for line in text.splitlines():
        match = _INDEX_ROW.match(line) or _INDEX_ROW_BLANK_NAME.match(line)
        if match is None:
            if "edgar/data/" in line:
                raise ValueError(f"form.idx row does not parse: {line.strip()!r}")
            continue
        position += 1
        cik, accession = _cik(match["cik"]), match["accession"]
        form, name = match["form"], match.groupdict().get("name") or ""
        accepted_at = acceptance.get(accession)
        if accepted_at is None:
            filed_on = date.fromisoformat(match["filed"])
            unstamped.append(UnstampedFiling(cik, name, form, accession, filed_on, position))
        else:
            entries.append(FilingIndexEntry(cik, name, form, accession, accepted_at))
    entries.sort(key=lambda e: (e.accepted_at, e.accession, e.cik))
    return FilingIndexParse(tuple(entries), tuple(unstamped))


# --- companies snapshot ----------------------------------------------------


@_fail_closed
def parse_company_tickers(
    payload: Mapping[str, Any], fetched_at: datetime
) -> list[CompanySnapshotEntry]:
    """`company_tickers_exchange.json` rows, each known at `fetched_at`.
    A row with no ticker after removing surrounding quotes, or no exchange, is skipped."""
    fetched_at = ensure_tz_aware_utc(fetched_at, field_name="fetched_at")
    fields = list(payload["fields"])
    at = {name: fields.index(name) for name in ("cik", "name", "ticker", "exchange")}
    entries: list[CompanySnapshotEntry] = []
    for row in payload["data"]:
        ticker, exchange = row[at["ticker"]], row[at["exchange"]]
        ticker = _trading_symbol(str(ticker)) if ticker is not None else ""
        if not ticker or not exchange:
            continue
        entries.append(
            CompanySnapshotEntry(
                _cik(row[at["cik"]]),
                str(row[at["name"]]),
                ticker,
                normalize_exchange(str(exchange)),
                fetched_at,
            )
        )
    return entries


# --- company facts ----------------------------------------------------------


@dataclass(frozen=True)
class UnstampedFact:
    """A company-facts entry whose accession has no known acceptance time."""

    cik: str
    fact_name: str
    accession: str
    filed_on: date


@dataclass(frozen=True)
class CompanyFactsParse:
    facts: tuple[FactRecord, ...]
    unstamped: tuple[UnstampedFact, ...]


@_fail_closed
def parse_company_facts(
    payload: Mapping[str, Any], names: Iterable[str], acceptance: Mapping[str, datetime]
) -> CompanyFactsParse:
    """Share-count entries named in `names` (any taxonomy, any unit) from a
    company-facts payload, undimensioned (`class_member = ""`), stamped
    from `acceptance`; entries it has no time for go to `unstamped`."""
    cik = _cik(payload["cik"])
    wanted = set(names)
    facts: list[FactRecord] = []
    unstamped: list[UnstampedFact] = []
    for concepts in payload["facts"].values():
        for fact_name, concept in concepts.items():
            if fact_name not in wanted:
                continue
            for entries in concept["units"].values():
                for entry in entries:
                    accepted_at = acceptance.get(entry["accn"])
                    if accepted_at is None:
                        filed_on = date.fromisoformat(entry["filed"])
                        unstamped.append(UnstampedFact(cik, fact_name, entry["accn"], filed_on))
                        continue
                    facts.append(
                        FactRecord(
                            cik,
                            fact_name,
                            date.fromisoformat(entry["end"]),
                            "",
                            float(entry["val"]),
                            entry["accn"],
                            accepted_at,
                        )
                    )
    facts.sort(key=lambda f: (f.accepted_at, f.accession, f.fact_name, f.as_of_date))
    return CompanyFactsParse(tuple(facts), tuple(unstamped))


# --- statement facts (#660) -------------------------------------------------------

#: Entry keys that would name a dimension. The companyfacts API carries no
#: segment facts by construction, so one of these is schema drift (pitfall P9).
_DIMENSION_KEYS = frozenset({"segment", "segments", "dimension", "dimensions"})


class SubmissionStamp(Protocol):
    """What `parse_statement_facts` reads from a submissions record (the
    stamps file's `SubmissionRecord` satisfies it): the filing's form and
    its acceptance, `None` for an accession settled as unstampable."""

    @property
    def form(self) -> str: ...

    @property
    def accepted_at(self) -> datetime | None: ...


@dataclass(frozen=True)
class StatementConflict:
    """A key one filing carries with two values for its winning tag in one
    unit (pitfall P13): withheld from that filing, never raised, so a later
    filing's clean value can be the vintage. `values` are sorted."""

    accession: str
    fact_name: str
    period_start: date | None
    period_end: date
    values: tuple[float, ...]

    @property
    def period_days(self) -> int:
        """`0` for an instant, else the duration in days (the key's)."""
        return 0 if self.period_start is None else (self.period_end - self.period_start).days


@dataclass(frozen=True)
class StatementFactsParse:
    """`parse_statement_facts`' result: one record per (accession, fact,
    period) the filing carries cleanly, the conflicts it withheld, and the
    counts of (filing, fact) pairs skipped for their unit (`non_unit`: the
    filing carries the fact only in units that are not read) and of
    entries withheld as malformed (`malformed`)."""

    records: tuple[StatementFactRecord, ...]
    conflicts: tuple[StatementConflict, ...]
    non_unit: int
    malformed: int


_StatementKey = tuple[str, str, date | None, date]  # accession, fact, start, end


def _statement_period(
    entry: Mapping[str, Any], stamp: SubmissionStamp | None
) -> tuple[date | None, date, float] | None:
    """An entry's `(start, end, value)`, or `None` when it is malformed: a
    value that is not a finite number, a start on or after its end (a
    zero-day duration is not an instant), or an end after the filing's
    acceptance date in New York (checked only when the stamp is known)."""
    raw = entry["val"]
    end = date.fromisoformat(entry["end"])
    start = date.fromisoformat(entry["start"]) if "start" in entry else None
    if isinstance(raw, bool) or not isinstance(raw, int | float) or not math.isfinite(raw):
        return None
    if start is not None and start >= end:
        return None
    accepted_at = None if stamp is None else stamp.accepted_at
    if accepted_at is not None and end > accepted_at.astimezone(_EASTERN).date():
        return None
    return start, end, float(raw)


_DAYS_PER_MONTH = 365.25 / 12


def duration_class(period_days: int) -> int:
    """Whole-month duration class for statement comparatives (#1034)."""
    return math.floor(period_days / _DAYS_PER_MONTH + 0.5)


@_fail_closed
def parse_statement_facts(
    payload: Mapping[str, Any],
    tags: Mapping[str, Sequence[str]],
    forms: Iterable[str],
    units: Sequence[str],
    acceptance: Mapping[str, SubmissionStamp],
    fact_units: Mapping[str, Sequence[str]] | None = None,
) -> StatementFactsParse:
    """As-filed statement-fact entries from a companyfacts payload (spec
    amendment 2026-10-03, #660; plan T77). Pure: reported values only, no
    derivation, no first-vintage choice (the ingest's, T77b).

    `tags` maps each canonical fact name to its ordered `taxonomy:tag`
    fallbacks (`edgar.statement_tags`). Per filing, fact and period:

    - **Period** is the entry's own `(start, end)`; `fy`, `fp` and `frame`
      are never read. No `start` is an instant (`period_start = None`).
    - **Form** is the submissions record's (`acceptance[accn].form`), never
      the entry's; a form outside `forms` drops the entry. An accession with
      no record yet is emitted with `accepted_at = None` and `form = ""`
      (unknown until submissions names it), unfiltered, so the ingest's hold
      rule sees it; a record with `accepted_at = None` (settled unstampable)
      keeps its form and filter and is emitted unstamped too.
    - **Units**: only `units` are read, first listed first (a fact named in
      `fact_units`, #2826, reads its own ordered list instead; `units` stays
      the fallback for every other name); entries in any
      other unit are skipped; a filing that carries a fact only in unread
      units, under every tag it uses for it, counts once on `non_unit`.
    - **Malformed** entries (see `_statement_period`) are withheld and
      counted; they are no value for the key and set no latest period.
    - **Precedence**: the first listed tag the filing carries (read unit,
      well formed) wins and is recorded in `xbrl_tag`. Two values for that
      tag in that unit withhold the key from this filing as a
      `StatementConflict` (never raised, and never a fall-back to the next
      tag); identical duplicates collapse.
    - **comparative** is TRUE when the period ends before the latest
      `period_end` the filing carries for the same fact and duration class.

    An entry naming a dimension raises `ValueError` (schema drift, P9), as
    does any malformed payload structure (a missing key)."""
    cik = _cik(payload["cik"])
    allowed_forms = frozenset(forms)
    per_fact_units = {name: list(own) for name, own in (fact_units or {}).items()}
    facts: Mapping[str, Any] = payload["facts"]
    # key -> (tag rank, unit rank) -> values; the filing's `filed` per key.
    values: dict[_StatementKey, dict[tuple[int, int], set[float]]] = {}
    filed: dict[_StatementKey, date] = {}
    malformed = 0
    # (accession, fact) pairs seen in an unread unit, and in a read one.
    unread: set[tuple[str, str]] = set()
    read: set[tuple[str, str]] = set()
    for fact_name, fallbacks in tags.items():
        read_units = per_fact_units.get(fact_name, units)
        unit_rank = {unit: rank for rank, unit in enumerate(read_units)}
        for tag_rank, tag in enumerate(fallbacks):
            taxonomy, _, local = tag.partition(":")
            concept = facts.get(taxonomy, {}).get(local)
            if concept is None:
                continue
            for unit, entries in concept["units"].items():
                for entry in entries:
                    if _DIMENSION_KEYS & entry.keys():
                        raise ValueError(
                            f"{tag} entry for {entry.get('accn')!r} names a dimension: {entry!r}"
                        )
                    accession = entry["accn"]
                    stamp = acceptance.get(accession)
                    if stamp is not None and stamp.form not in allowed_forms:
                        continue
                    if unit not in unit_rank:
                        unread.add((accession, fact_name))
                        continue
                    read.add((accession, fact_name))
                    period = _statement_period(entry, stamp)
                    if period is None:
                        malformed += 1
                        continue
                    start, end, value = period
                    key = (accession, fact_name, start, end)
                    values.setdefault(key, {}).setdefault((tag_rank, unit_rank[unit]), set()).add(
                        value
                    )
                    entry_filed = date.fromisoformat(entry["filed"])
                    filed[key] = min(filed.get(key, entry_filed), entry_filed)

    non_unit = len(unread - read)
    latest: dict[tuple[str, str, int], date] = {}
    for accession, fact_name, start, end in values:
        days = 0 if start is None else (end - start).days
        group = (accession, fact_name, duration_class(days))
        if group not in latest or end > latest[group]:
            latest[group] = end

    records: list[StatementFactRecord] = []
    conflicts: list[StatementConflict] = []
    for key, candidates in values.items():
        accession, fact_name, start, end = key
        tag_rank, rank_of_unit = min(candidates)
        found = sorted(candidates[(tag_rank, rank_of_unit)])
        if len(found) > 1:
            conflicts.append(StatementConflict(accession, fact_name, start, end, tuple(found)))
            continue
        stamp = acceptance.get(accession)
        days = 0 if start is None else (end - start).days
        records.append(
            StatementFactRecord(
                cik=cik,
                fact_name=fact_name,
                xbrl_tag=tags[fact_name][tag_rank],
                period_start=start,
                period_end=end,
                value=found[0],
                unit=per_fact_units.get(fact_name, units)[rank_of_unit],
                form="" if stamp is None else stamp.form,
                accession=accession,
                accepted_at=None if stamp is None else stamp.accepted_at,
                filed=filed[key],
                comparative=end < latest[(accession, fact_name, duration_class(days))],
            )
        )
    records.sort(
        key=lambda r: (
            r.accepted_at is None,
            r.accepted_at or datetime.min.replace(tzinfo=UTC),
            r.accession,
            r.fact_name,
            r.period_end,
            r.period_days,
        )
    )
    conflicts.sort(key=lambda c: (c.accession, c.fact_name, c.period_end, c.period_days))
    return StatementFactsParse(tuple(records), tuple(conflicts), non_unit, malformed)


# --- SGML header ---------------------------------------------------------------

_HEADER_FIELD = re.compile(r"^\s*(?P<key>[A-Z][A-Z0-9 -]*?):\s*(?P<value>.*?)\s*$")
_SIC = re.compile(r"\[(\d{4})\]")


_SGML_ACCESSION = re.compile(r"^ACCESSION NUMBER:\s*(\S+)\s*$", re.MULTILINE)
_SGML_ACCEPTANCE = re.compile(r"<ACCEPTANCE-DATETIME>(\d{14})")


def _eastern_acceptance(stamp: str) -> datetime:
    naive = datetime.strptime(stamp, "%Y%m%d%H%M%S")  # noqa: DTZ007
    # fold=1: in the repeated hour when clocks go back, take the later
    # (EST) instant, never the earlier one.
    return naive.replace(tzinfo=_EASTERN, fold=1).astimezone(UTC)


class SgmlTruncatedError(ValueError):
    """The fetched range ends before `</SEC-HEADER>` (#1494): a longer range may read."""


class SgmlNoAcceptanceError(ValueError):
    """The header carries no `ACCEPTANCE-DATETIME` (pre-2001 filings, #1494)."""


def sgml_acceptance(text: str, accession: str) -> datetime:
    """The SGML header's `ACCEPTANCE-DATETIME` (Eastern wall clock) as UTC, for
    any form: unlike `parse_sgml_header` it never resolves an issuer, so a
    Form 3/4/5 header (ISSUER and REPORTING-OWNER blocks) reads too (#1494).
    Only the text before `</SEC-HEADER>` is read. Raises `ValueError` for a
    header naming another accession, `SgmlTruncatedError` for a truncated one
    and `SgmlNoAcceptanceError` for one with no acceptance (pre-2001 filings)."""
    header, closed, _ = text.partition("</SEC-HEADER>")
    if not closed:
        raise SgmlTruncatedError("SGML header is truncated: no </SEC-HEADER>")
    named = _SGML_ACCESSION.search(header)
    if named is None or named.group(1) != accession:
        raise ValueError(f"SGML header for {accession} names {named.group(1) if named else None}")
    stamp = _SGML_ACCEPTANCE.search(header)
    if stamp is None:
        raise SgmlNoAcceptanceError("SGML header has no ACCEPTANCE-DATETIME")
    return _eastern_acceptance(stamp.group(1))


@_fail_closed
def parse_sgml_header(text: str, cik: str | None = None) -> FilingHeader:
    """A filing's SGML header: form, accession, acceptance (Eastern time in
    the header, returned as UTC) and the issuer's CIK and SIC. The issuer is
    the SUBJECT COMPANY when there is one (a 25-NSE is filed by the
    exchange), else the FILER. A header naming several issuers (a combined
    10-K has one FILER block per co-registrant) raises unless `cik` picks
    one. A missing SIC is `None`.

    Only the text before `</SEC-HEADER>` is read: the fetched range goes on
    into the filer's own documents, whose text must never be taken for a
    header field. A range cut before `</SEC-HEADER>` raises."""
    header, closed, _ = text.partition("</SEC-HEADER>")
    if not closed:
        raise ValueError("SGML header is truncated: no </SEC-HEADER>")
    text = header
    stamp = _SGML_ACCEPTANCE.search(text)
    if stamp is None:
        raise ValueError("SGML header has no ACCEPTANCE-DATETIME")
    accepted_at = _eastern_acceptance(stamp.group(1))

    fields: dict[str, str] = {}
    blocks: dict[str, list[dict[str, str]]] = {}
    block: dict[str, str] | None = None
    for line in text.splitlines():
        if line.startswith("<") or not line.strip():
            continue
        if not line.startswith((" ", "\t")) and line.rstrip().endswith(":"):
            block = {}
            blocks.setdefault(line.strip().rstrip(":"), []).append(block)
            continue
        match = _HEADER_FIELD.match(line)
        if match is None:
            continue
        key, value = match["key"], match["value"]
        if block is not None and line.startswith((" ", "\t")):
            block.setdefault(key, value)
        else:
            fields.setdefault(key, value)
    issuers = blocks.get("SUBJECT COMPANY") or blocks.get("FILER") or []
    by_cik = {_cik(b["CENTRAL INDEX KEY"]): b for b in issuers if b.get("CENTRAL INDEX KEY")}
    if not by_cik:
        raise ValueError("SGML header names no CENTRAL INDEX KEY")
    if cik is not None:
        if _cik(cik) not in by_cik:
            raise ValueError(f"SGML header names no issuer {cik!r}")
        chosen = _cik(cik)
    elif len(by_cik) == 1:
        chosen = next(iter(by_cik))
    else:
        raise ValueError(f"SGML header names {len(by_cik)} issuers; pass cik")
    issuer = by_cik[chosen]
    sic_match = _SIC.search(issuer.get("STANDARD INDUSTRIAL CLASSIFICATION", ""))
    return FilingHeader(
        cik=chosen,
        accession=fields["ACCESSION NUMBER"],
        form=fields["CONFORMED SUBMISSION TYPE"],
        sic=int(sic_match.group(1)) if sic_match else None,
        accepted_at=accepted_at,
    )


# --- SEC ownership event forms (T305, #2435) ---------------------------------------
#
# Pure parsers for the 13D and Form 4 records of the `events.sec_forms` list. Nothing
# here touches the store, the network or `master.issuer_forms`: the fetch layer and the
# tables are T306/T307. The acceptance instant is never read from these payloads (it
# comes from the submissions JSON), only identity and the filer-typed fields do. A
# payload with no reliable identity raises `ValueError` (the caller counts
# `sec_forms_identity_missing`); a Form 4 row with a missing or unparseable required
# field is skipped and counted in the parse, never defaulted.

#: Bump to make accessions whose identity was terminal (`sec_forms_identity_missing`) be
#: retried: a different parser may read what this one could not. Separate from every
#: cache version, so a cache bump never retries them and this bump never re-keys a cache.
SEC_FORMS_PARSER_VERSION: Final[int] = 1


@dataclass(frozen=True)
class FilingParties:
    """A 13D's target issuer(s) and reporting persons, as zero-padded CIKs in document
    order, each once."""

    subject_ciks: tuple[str, ...]
    filer_ciks: tuple[str, ...]


def _unique(ciks: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(ciks))


@_fail_closed
def parse_sgml_13d_parties(text: str, accession: str) -> FilingParties:
    """The `SUBJECT COMPANY` (target) and `FILED BY` (reporting persons) blocks of an
    unstructured SC 13D or SC 13D/A SGML header. Only the text before `</SEC-HEADER>`
    is read. Raises `ValueError` for a truncated header, one naming another accession,
    or one lacking a CENTRAL INDEX KEY in either block."""
    header, closed, _ = text.partition("</SEC-HEADER>")
    if not closed:
        raise ValueError("SGML header is truncated: no </SEC-HEADER>")
    named = _SGML_ACCESSION.search(header)
    if named is None or named.group(1) != accession:
        raise ValueError(f"SGML header for {accession} names {named.group(1) if named else None}")
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    for line in header.splitlines():
        if line.startswith("<") or not line.strip():
            continue
        if not line.startswith((" ", "\t")):
            title = line.strip()
            current = title.rstrip(":") if title.endswith(":") else None
            continue
        match = _HEADER_FIELD.match(line)
        if (
            current in ("SUBJECT COMPANY", "FILED BY")
            and match
            and (match["key"] == "CENTRAL INDEX KEY" and match["value"])
        ):
            blocks.setdefault(current, []).append(_cik(match["value"]))
    subjects, filers = (
        _unique(blocks.get("SUBJECT COMPANY", ())),
        _unique(blocks.get("FILED BY", ())),
    )
    if not subjects or not filers:
        raise ValueError(f"{accession}: SGML header names no CENTRAL INDEX KEY for a party")
    return FilingParties(subjects, filers)


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _xml_root(xml_text: str) -> ET.Element:
    """Parse with stdlib expat (no external entities or DTD fetch; entity expansion is
    bounded, expat >= 2.4) and drop namespaces, so one path reads either spelling."""
    root = ET.fromstring(xml_text)
    for element in root.iter():
        element.tag = _local(element.tag)
    return root


def _child_text(element: ET.Element, path: str) -> str:
    return (element.findtext(path) or "").strip()


@_fail_closed
def parse_schedule_13d_xml(xml_text: str) -> FilingParties:
    """A structured `SCHEDULE 13D` (or `/A`): the target is the cover page's
    `issuerCIK`, the filers its `reportingPersonCIK` entries. The submitting filer's
    credentials are not a reporting person. Raises `ValueError` when either is
    missing."""
    root = _xml_root(xml_text)
    subjects = [
        _cik(c) for e in root.iterfind(".//issuerInfo/issuerCIK") if (c := (e.text or "").strip())
    ]
    filers = [
        _cik(c)
        for e in root.iterfind(".//reportingPersonInfo/reportingPersonCIK")
        if (c := (e.text or "").strip())
    ]
    if not subjects:
        raise ValueError("SCHEDULE 13D has no issuerCIK")
    if not filers:
        raise ValueError("SCHEDULE 13D has no reportingPersonCIK")
    return FilingParties(_unique(subjects), _unique(filers))


@dataclass(frozen=True)
class Form4Transaction:
    """One non-derivative Form 4 transaction for one reporting owner. `line_no` is the
    zero-based position among the document's `nonDerivativeTransaction` elements only
    (holdings never count; a skipped row still holds its position). Dates are the
    filer-typed calendar dates, never a clock; `price` and `shares_owned_after` are
    `None` when the XML gives none, never zero-filled."""

    issuer_cik: str
    filer_cik: str
    line_no: int
    is_director: bool
    is_officer: bool
    is_ten_percent_owner: bool
    is_other: bool
    transaction_date: date
    deemed_execution_date: date | None
    transaction_code: str
    acquired_disposed: str
    shares: Decimal
    price: Decimal | None
    shares_owned_after: Decimal | None
    ownership_form: str
    security_title: str
    date_of_original_submission: date | None


@dataclass(frozen=True)
class Form4Parse:
    """A Form 4 or 4/A: the issuer, every reporting owner, the rows read (one per owner
    and transaction) and the count of transactions skipped for a missing or unparseable
    required field (`sec_forms_form4_row_skipped`)."""

    issuer_cik: str
    filer_ciks: tuple[str, ...]
    transactions: tuple[Form4Transaction, ...]
    skipped: int


_XML_DATE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})(?:Z|[+-]\d{2}:\d{2})?\s*$")
_FLAG_TRUE = frozenset({"1", "true"})


class _BadField(ValueError):
    """A required Form 4 row field is missing or unparseable."""


def _xml_date(text: str) -> date:
    match = _XML_DATE.match(text)
    if match is None:
        raise _BadField(f"not a date: {text!r}")
    try:
        return date.fromisoformat(match.group(1))
    except ValueError as e:
        raise _BadField(f"invalid date: {text!r}") from e


def _xml_decimal(text: str) -> Decimal:
    value = Decimal(text.replace(",", "").strip())
    if not value.is_finite():
        raise _BadField(f"not a finite number: {text!r}")
    return value


def _flag(owner: ET.Element, name: str) -> bool:
    return _child_text(owner, f"reportingOwnerRelationship/{name}").lower() in _FLAG_TRUE


@_fail_closed
def parse_form4(xml_text: str) -> Form4Parse:
    """A Form 4 or 4/A `ownershipDocument`: every non-derivative transaction for every
    reporting owner (a joint filing keeps one row per owner and transaction, with that
    owner's relationship flags). Derivative (Table II) rows and `nonDerivativeHolding`
    rows are not read. A transaction lacking a code, date, acquired/disposed flag,
    share count or direct/indirect flag, or carrying a present-but-unparseable number
    or date, is skipped and counted, and the filing's other rows stand. Raises
    `ValueError` for no `issuerCik`, no reporting owner with an `rptOwnerCik`, or one
    owner CIK listed twice (identity missing or ambiguous)."""
    root = _xml_root(xml_text)
    issuer = _child_text(root, "issuer/issuerCik")
    if not issuer:
        raise ValueError("Form 4 has no issuerCik")
    issuer_cik = _cik(issuer)
    owners: list[tuple[str, ET.Element]] = []
    for owner in root.iterfind("reportingOwner"):
        raw = _child_text(owner, "reportingOwnerId/rptOwnerCik")
        if not raw:
            raise ValueError("Form 4 reporting owner has no rptOwnerCik")
        owners.append((_cik(raw), owner))
    if len({cik for cik, _ in owners}) != len(owners):
        # Two blocks for one owner would repeat (filer_cik, line_no) with possibly
        # different relationship flags: the identity is ambiguous, so none is guessed.
        raise ValueError("Form 4 lists a reporting owner CIK more than once")
    if not owners:
        raise ValueError("Form 4 has no reportingOwner")
    original_text = _child_text(root, "dateOfOriginalSubmission")
    try:
        original = _xml_date(original_text) if original_text else None
    except _BadField:
        original = None

    parsed: list[dict[str, Any] | None] = []
    for element in root.iterfind("nonDerivativeTable/nonDerivativeTransaction"):
        parsed.append(_form4_fields(element))
    rows = tuple(
        Form4Transaction(
            issuer_cik=issuer_cik,
            filer_cik=cik,
            line_no=line_no,
            is_director=_flag(owner, "isDirector"),
            is_officer=_flag(owner, "isOfficer"),
            is_ten_percent_owner=_flag(owner, "isTenPercentOwner"),
            is_other=_flag(owner, "isOther"),
            date_of_original_submission=original,
            **fields,
        )
        for cik, owner in owners
        for line_no, fields in enumerate(parsed)
        if fields is not None
    )
    skipped = sum(1 for fields in parsed if fields is None)
    ordered = tuple(
        sorted(rows, key=lambda r: (r.line_no, [c for c, _ in owners].index(r.filer_cik)))
    )
    return Form4Parse(issuer_cik, _unique(c for c, _ in owners), ordered, skipped)


def _form4_fields(element: ET.Element) -> dict[str, Any] | None:
    """The owner-independent fields of one `nonDerivativeTransaction`, or `None` when a
    required one is missing or unparseable (the row is skipped, never defaulted)."""

    def value(path: str) -> str:
        return _child_text(element, f"{path}/value")

    try:
        code = _child_text(element, "transactionCoding/transactionCode")
        acquired = value("transactionAmounts/transactionAcquiredDisposedCode").upper()
        ownership = value("ownershipNature/directOrIndirectOwnership").upper()
        shares_text = value("transactionAmounts/transactionShares")
        date_text = value("transactionDate")
        if not code or acquired not in ("A", "D") or ownership not in ("D", "I"):
            return None
        if not shares_text or not date_text:
            return None
        price_text = value("transactionAmounts/transactionPricePerShare")
        owned_text = value("postTransactionAmounts/sharesOwnedFollowingTransaction")
        deemed_text = value("deemedExecutionDate")
        try:
            deemed = _xml_date(deemed_text) if deemed_text else None
        except _BadField:
            deemed = None  # optional: an invalid date is absent, as dateOfOriginalSubmission
        return {
            "transaction_date": _xml_date(date_text),
            "deemed_execution_date": deemed,
            "transaction_code": code,
            "acquired_disposed": acquired,
            "shares": _xml_decimal(shares_text),
            "price": _xml_decimal(price_text) if price_text else None,
            "shares_owned_after": _xml_decimal(owned_text) if owned_text else None,
            "ownership_form": ownership,
            "security_title": value("securityTitle"),
        }
    except (_BadField, InvalidOperation, ValueError):
        return None


# --- cover page (iXBRL) -----------------------------------------------------------


@dataclass(frozen=True)
class CoverPageParse:
    """A cover page's registered classes, and its share counts per class."""

    cover: CoverPage
    facts: tuple[FactRecord, ...]
    #: Contexts dimensioned by anything but the class axis (a co-registrant's
    #: `dei:LegalEntityAxis`): reported, never read as the filer's own.
    other_contexts: tuple[str, ...] = ()
    #: Listings with a trading symbol but no title or exchange, skipped and
    #: counted (owner decision #224, as `FsnFiling.incomplete_listings`;
    #: #609 C1): the filing's shares and complete listings are kept.
    incomplete_listings: int = 0
    #: Exchange-axis listing contexts whose member MIC names another exchange
    #: than their `SecurityExchangeName` (#1541): counted, and the value is
    #: written. Always 0 unless parsed with `exchange_axis=True`.
    exchange_axis_mismatch: int = 0


def _is_nil(element: Any) -> bool:
    """Whether an iXBRL fact element carries `xsi:nil="true"` (any prefix:
    filers write `xs:nil` too): a fact that reports no value."""
    return any(
        str(key).rsplit(":", 1)[-1].lower() == "nil" and str(value).strip().lower() == "true"
        for key, value in element.attrib.items()
    )


@dataclass(frozen=True)
class _DeiFacts:
    #: (local name, value, context) of each cover concept, in document order.
    cover: list[tuple[str, str, dict[str, Any]]]
    #: The `dei:EntityCentralIndexKey` values, read only to name the filer
    #: of a cover that carries no cover concept (#609 C3).
    ciks: set[str]


def _dei_facts(document: bytes, accession: str) -> _DeiFacts:
    """(local name, value, context) of each cover-page `dei:` fact this
    module reads, in document order. A repeated fact (same concept, context
    and value) is kept once; the same concept and context with two values,
    or a value whose iXBRL format did not apply, raises: either would give
    a silently wrong record. A nil fact (`xsi:nil="true"`, #609 C2) reports
    nothing and is skipped; a nil fact that also has text raises (#615)."""
    # Imported here: loading `edgar` pulls in the whole package, which only
    # cover-page parsing needs.
    from edgar.documents.strategies.xbrl_extraction import XBRLExtractor

    tree = lxml.html.fromstring(document)
    extractor = XBRLExtractor()  # type: ignore[no-untyped-call]
    seen: dict[tuple[str, str], str] = {}
    out: list[tuple[str, str, dict[str, Any]]] = []
    ciks: set[str] = set()
    for element in tree.iter():
        fact = extractor.extract_fact(element)
        if fact is None or not fact.concept.startswith("dei:"):
            continue
        name = fact.concept.removeprefix("dei:")
        if name == _CIK_CONCEPT:
            ciks.add(str(fact.value).strip())
            continue
        if name not in _COVER_CONCEPTS:
            continue
        if _is_nil(element):
            text = "".join(element.itertext()).strip()
            if text:  # #615: an XBRL inconsistency, never a silent skip
                raise ValueError(f"{accession}: dei:{name} is nil but has text {text[:40]!r}")
            continue
        issue = (fact.metadata or {}).get("format_issue")
        value = _trading_symbol(str(fact.value)) if name == "TradingSymbol" else fact.value
        if name == "SecurityExchangeName" and _is_exchange_name_format(element):
            # #3230: edgartools' `exchnameen` rejects some registered venues'
            # written names ("Cboe BZX Exchange, Inc.") and maps others to
            # codes this table lacks ("NYSE Chicago, Inc." -> `NYSECHX`); a
            # name the exact-name table holds is read by the table. Any other
            # name keeps the transform's value or its failure.
            code = _registered_exchange("".join(element.itertext()))
            if code is not None:
                issue, value = None, code
        if issue:
            raise ValueError(f"{accession}: dei:{name}: {issue}")
        context = fact.context or {}
        if name == "TradingSymbol" and not value:
            continue  # quote-only text is no symbol, never an empty ticker
        key = (name, str(context.get("id", "")))
        if key in seen:
            if seen[key] != value:
                raise ValueError(f"{accession}: dei:{name} has two values in context {key[1]!r}")
            continue
        seen[key] = value
        out.append((name, value, context))
    return _DeiFacts(out, ciks)


def _is_exchange_name_format(element: Any) -> bool:
    """Whether an iXBRL element declares the `ixt-sec:exchnameen` format."""
    fmt = str(element.get("format") or "")
    return fmt.rsplit(":", 1)[-1].strip().lower() == "exchnameen"


@_fail_closed
def parse_cover_page(
    document: bytes,
    *,
    accession: str,
    accepted_at: datetime,
    exchange_axis: bool = False,
    split_contexts: bool = False,
) -> CoverPageParse:
    """The listed classes (`Security12bTitle`, `TradingSymbol`,
    `SecurityExchangeName`, grouped by context) and the
    `EntityCommonStockSharesOutstanding` facts of one periodic filing's
    primary iXBRL document, all known at `accepted_at` (the caller's
    acceptance time for `accession`).

    Each class is one context holding one title, one symbol and one
    exchange; a class listed on a second exchange is a second context. A
    title with no symbol (notes with `NoTradingSymbolFlag`) is not a
    listing; a symbol with no title or no exchange is skipped and counted
    in `incomplete_listings` (owner decision #224, as the FSN path); a fact
    with no context raises. A nil fact (`xsi:nil="true"`) is skipped, and
    one that also has text raises (#615). A context dimensioned by any axis
    other than the class axis (a co-registrant in a combined filing) is
    skipped and returned in `other_contexts`: its shares and listings are
    not the filer's.

    With `exchange_axis` (`edgar.exchange_axis_listings`, #1541) the allowed
    axis set is {the class axis, `dei:EntityListingsExchangeAxis`}: a context
    dimensioned by the exchange axis, alone or beside the class axis, is a
    listing context like an undimensioned one, and any other axis still goes
    to `other_contexts`. Each context is still one listing. The exchange
    written is still `normalize_exchange(SecurityExchangeName)`; a member MIC
    naming another exchange is counted in `exchange_axis_mismatch` and the
    value wins. A shares fact keeps its class member (`""` without one); two
    shares facts of one member and date in different contexts collapse when
    equal and raise when not. With it off (the default) the parse is today's.

    A cover with no listing, shares or title fact at all (a registrant
    with no listed class that reports no share count) is an empty parse for
    the one CIK its `dei:EntityCentralIndexKey` names; with no such CIK it
    raises.

    With `split_contexts` (`edgar.cover_split_contexts`, #1651), two tagging
    patterns real issuers use are also read. (1) `us-gaap:CapitalUnitsByClassAxis`
    and `us-gaap:StatementEquityComponentsAxis` are class axes like
    `StatementClassOfStockAxis` (Fifth Third, NiSource). The axis and member
    together identify a class, so facts on different axes never merge. (2) A class
    whose listing facts sit in several contexts of one class member (Abbott
    2020: the title on an undimensioned context, the symbol and exchange on
    the XNYS context, a second exchange on the XCHI context; P&G 2023: title
    and symbol on the class context, the exchange on a context that adds the
    exchange axis) is one listing per distinct `SecurityExchangeName`, the
    title and symbol being the class's own. The merge happens only when the
    class's contexts name at most one title and one symbol; with two it falls
    back to one listing per context, as with the switch off. Never a ticker
    the filing does not tag.

    The join is keyed by class (#1651, #1675): one class-axis member on one
    axis, or the contexts with no class-axis member at all (the
    undimensioned context and its exchange-axis siblings), so a fact in a
    context with another member, or on another axis, never joins. And since
    T193 (#1682) a class whose title names debt, an equity or
    purchase-contract unit, a unit of several instruments, a warrant or a
    right (`joinable_title`) is read one context at a time, as with the
    switch off."""
    accepted_at = ensure_tz_aware_utc(accepted_at, field_name="accepted_at")
    dei = _dei_facts(document, accession)
    facts = dei.cover
    if not facts and len(dei.ciks) == 1:  # nothing to list or count (#609 C3)
        [raw_cik] = dei.ciks
        if not re.fullmatch(r"[0-9]{1,10}", raw_cik):  # ASCII only: it names cache files
            raise ValueError(f"{accession}: cover-page EntityCentralIndexKey is not a CIK")
        return CoverPageParse(CoverPage(_cik(raw_cik), accession, accepted_at, ()), ())
    entities = {(context.get("scheme"), context.get("entity")) for _, _, context in facts}
    if len(entities) != 1:
        raise ValueError(f"{accession}: cover page names {len(entities)} entities")
    scheme, entity = entities.pop()
    if scheme != _CIK_SCHEME or not entity:
        raise ValueError(f"{accession}: cover-page entity is not a CIK: {scheme!r} {entity!r}")
    cik = _cik(entity)

    class_axes = (
        {_CLASS_AXIS, _CAPITAL_UNITS_AXIS, _EQUITY_COMPONENTS_AXIS}
        if split_contexts
        else {_CLASS_AXIS}
    )
    allowed = class_axes | ({_EXCHANGE_AXIS} if exchange_axis else set())
    classes: dict[str, dict[str, str]] = {}
    class_of: dict[str, tuple[str, str]] = {}
    exchange_members: dict[str, str] = {}
    shares: list[FactRecord] = []
    share_values: dict[tuple[str, str], list[tuple[float, bool]]] = {}
    other: set[str] = set()
    for name, value, context in facts:
        if not context.get("id"):
            raise ValueError(f"{accession}: dei:{name} has no context")
        dimensions = context.get("dimensions") or {}
        if set(dimensions) - allowed or len(class_axes & set(dimensions)) > 1:
            other.add(context["id"])
            continue
        if name == _SHARES_CONCEPT and class_axes.intersection(dimensions.keys()) - {_CLASS_AXIS}:
            other.add(context["id"])  # these axes' share counts are not common totals
            continue
        class_axis = next(iter(class_axes & set(dimensions)), _CLASS_AXIS)
        if name != _SHARES_CONCEPT:
            classes.setdefault(context["id"], {})[name] = value
            class_of[context["id"]] = (
                class_axis if class_axis in dimensions else "",
                normalize_class_member(str(dimensions.get(class_axis, ""))),
            )
            if _EXCHANGE_AXIS in dimensions:
                exchange_members[context["id"]] = str(dimensions[_EXCHANGE_AXIS])
        elif name == _SHARES_CONCEPT:
            member = normalize_class_member(str(dimensions.get(class_axis, "")))
            count = float(Decimal(value))
            if exchange_axis:
                # #1541: an exchange-axis fact beside another fact of the same
                # (normalized) member and date carries the same count (collapsed)
                # or a conflict (fail closed), whatever the document order;
                # facts without the axis are compared only with axis facts, so
                # pairs without it are as today.
                key, on_axis = (member, str(context["instant"])), _EXCHANGE_AXIS in dimensions
                held = share_values.setdefault(key, [])
                compared = held if on_axis else [h for h in held if h[1]]
                if compared:
                    if any(other_count != count for other_count, _ in compared):
                        raise ValueError(
                            f"{accession}: two share values for {member or 'no class'} on {key[1]}"
                        )
                    continue  # the same count again: collapsed
                held.append((count, on_axis))
            shares.append(
                FactRecord(
                    cik,
                    _SHARES_CONCEPT,
                    date.fromisoformat(context["instant"]),
                    member,
                    count,
                    accession,
                    accepted_at,
                )
            )

    class_titles: dict[tuple[str, str], set[str]] = {}
    class_symbols: dict[tuple[str, str], set[str]] = {}
    class_has_exchange: set[tuple[str, str]] = set()
    for context_id, group in classes.items():
        class_key = class_of[context_id]
        if "Security12bTitle" in group:
            class_titles.setdefault(class_key, set()).add(group["Security12bTitle"])
        if "TradingSymbol" in group:
            class_symbols.setdefault(class_key, set()).add(group["TradingSymbol"])
        if "SecurityExchangeName" in group:
            class_has_exchange.add(class_key)

    listings: list[CoverListing] = []
    incomplete = mismatched = 0
    # T193: a unit, note, warrant or right class is never joined (`joinable_title`).
    unjoinable = {k for k, titles in class_titles.items() if not all(map(joinable_title, titles))}
    for context_id, group in classes.items():
        title, symbol = group.get("Security12bTitle"), group.get("TradingSymbol")
        exchange = group.get("SecurityExchangeName")
        class_key = class_of[context_id]
        if (
            split_contexts
            and len(class_titles.get(class_key, ())) <= 1
            and len(class_symbols.get(class_key, ())) <= 1
            and class_key not in unjoinable
        ):
            # #1651: the class's title and symbol are the class's own, wherever
            # its contexts put them; a context with no exchange of its own is
            # covered by a sibling that has one.
            [title, *_] = class_titles.get(class_key) or [title]
            [symbol, *_] = class_symbols.get(class_key) or [symbol]
            if exchange is None and class_key in class_has_exchange:
                continue
        if symbol is None:
            continue  # notes and other classes with no trading symbol
        if title is None or exchange is None:
            incomplete += 1  # skipped and counted, not a failure (owner, #224; #609 C1)
            continue
        code = normalize_exchange(exchange)
        axis_member = exchange_members.get(context_id)
        if axis_member is not None and _exchange_axis_mismatch(axis_member, code):
            mismatched += 1  # counted; the value wins (#1541 open question 1)
        listing = CoverListing(title, symbol, code)
        if split_contexts and listing in listings:
            continue  # one listing per distinct exchange (#1651)
        listings.append(listing)
    return CoverPageParse(
        CoverPage(cik, accession, accepted_at, tuple(listings)),
        tuple(shares),
        tuple(sorted(other)),
        incomplete,
        mismatched,
    )


# --- Forms 25 and 25-NSE ------------------------------------------------------------


def parse_8a_exchange_transfer(
    html_text: str, *, old_class: str, old_exchange: str, accepted_day: date
) -> tuple[str, date] | None:
    """Read an 8-A's 12(b) class table, fail closed on ambiguity.

    The form must name the Form 25 class and one destination exchange in its
    registration table. An explicit first-trading date wins; otherwise the
    next session after acceptance is the earliest defensible start.
    """
    from tradepartner.calendar import next_session

    # No transfer wording is required: the pairing (a Form 25 for the class on
    # its old exchange within the window) is the transfer; USAC's and SUN's
    # 2026 8-A12Bs for the Texas Stock Exchange say only the class and venue.
    plain = _form25_html_text(html_text)
    start = re.search(r"securities to be registered pursuant to section\s*12\(b\)", plain, re.I)
    if start is None:
        return None
    stop = re.search(r"if this form relates to the registration", plain[start.end() :], re.I)
    if stop is None:
        return None
    section = plain[start.end() : start.end() + stop.start()]
    title = re.sub(r"[^a-z0-9]+", " ", old_class.split(",", 1)[0].lower()).strip()
    section_words = re.sub(r"[^a-z0-9]+", " ", section.lower())
    if not title or title not in section_words:
        return None
    venues = {
        code
        for code, pattern in (
            ("NASDAQ", r"\b(?:the\s+)?nasdaq\s+stock\s+market\b"),
            ("NYSE", r"\bnew\s+york\s+stock\s+exchange\b"),
            ("TXSE", r"\btexas\s+stock\s+exchange\b"),
            ("NYSE_AMERICAN", r"\bnyse\s+american\b"),
        )
        if re.search(pattern, section, re.I)
    }
    if len(venues) != 1:
        return None
    exchange = venues.pop()
    if exchange == old_exchange:
        return None
    day = next_session(accepted_day)
    begun = re.search(
        r"\b(?:begin|commence|start)\b[^.]{0,180}?\b"
        r"(January|February|March|April|May|June|July|August|September|October|November|December)"
        r"\s+(\d{1,2}),\s+(20\d{2})",
        plain,
        re.I,
    )
    if begun is not None:
        stated = (
            datetime.strptime(f"{begun.group(1)} {begun.group(2)} {begun.group(3)}", "%B %d %Y")
            .replace(tzinfo=UTC)
            .date()
        )
        if stated < accepted_day:
            return None
        day = stated
    return exchange, day


@_fail_closed
def parse_delisting(
    xml_text: str, *, form: str, accession: str, accepted_at: datetime
) -> DelistingFiling:
    """A Form 25 or 25-NSE primary document (`notificationOfRemoval`): the
    issuer, the class description and the exchange removing it, known at
    `accepted_at`. `effective_on` is left to the store's Rule 12d2-2
    default; the notice itself states no effective date."""
    if form.removesuffix("/A") not in _DELISTING_FORMS:
        raise ValueError(f"{accession}: not a delisting form: {form!r}")
    accepted_at = ensure_tz_aware_utc(accepted_at, field_name="accepted_at")
    # Stdlib expat: no external entities or DTD fetching, and entity
    # expansion is bounded (expat >= 2.4 billion-laughs protection).
    root = ET.fromstring(xml_text)

    def text(path: str) -> str:
        found = root.findtext(path)
        if found is None or not found.strip():
            raise ValueError(f"{accession}: {form} has no {path}")
        return found.strip()

    class_title = (root.findtext("descriptionClassSecurity") or "").strip()
    if not class_title:
        # Owner 2026-10-02 (#609 D1): which class is removed is never
        # guessed (ACCO Brands' 25-NSE names none while the issuer stays
        # listed), so the notice stays a failure for the owner to accept.
        raise ValueError(
            f"{accession}: {form} names no class of security (descriptionClassSecurity is "
            "missing or blank); the class is not guessed, so the notice is not recorded"
        )

    return DelistingFiling(
        cik=_cik(text("issuer/cik")),
        form=form,
        class_title=class_title,
        exchange=normalize_exchange(text("exchange/entityName")),
        accession=accession,
        accepted_at=accepted_at,
    )


#: The forms an issuer files as an HTML document (#3084): its own Form 25
#: and amendment. An exchange's 25-NSE is always the XML form, so an HTML
#: 25-NSE is never read here.
HTML_DELISTING_FORMS: Final = frozenset({"25", "25/A"})

#: The venues an HTML Form 25's issuer block can name, in match order (a
#: longer NYSE name before plain NYSE). Nasdaq's tiers ("The Nasdaq Capital
#: Market") are one code, as `_MIC_EXCHANGES` reads them; Nasdaq BX and PHLX
#: are other venues and match none.
_FORM25_HTML_EXCHANGE = re.compile(
    r"\b(?:(?P<NYSE_AMERICAN>NYSE\s*(?:AMERICAN|MKT|AMEX)|AMERICAN\s+STOCK\s+EXCHANGE)"
    r"|(?P<NYSE_ARCA>NYSE\s*ARCA)"
    r"|(?P<NYSE_CHICAGO>NYSE\s+CHICAGO|CHICAGO\s+STOCK\s+EXCHANGE)"
    r"|(?P<NYSE_NATIONAL>NYSE\s+NATIONAL)"
    r"|(?P<CBOE_BZX>CBOE\s+BZX|BATS\s+BZX)"
    r"|(?P<OTHER>NASDAQ\s+(?:OMX\s+)?(?:BX|PHLX))"
    r"|(?P<NASDAQ>NASDAQ)"
    r"|(?P<NYSE>NEW\s+YORK\s+STOCK\s+EXCHANGE|NYSE))\b",
    re.IGNORECASE,
)
#: The form's printed labels (General Instructions layout): the issuer and
#: exchange stand above the first, the address above the second's line, the
#: class above the third.
_FORM25_ISSUER_LABEL = re.compile(
    r"\(\s*exact\s+name\s+of\s+(?:the\s+)?(?:issuer|registrant)", re.I
)
_FORM25_ADDRESS_LABEL = re.compile(r"\(\s*address\b[^()<]{0,400}\)", re.I)
_FORM25_CLASS_LABEL = re.compile(
    r"\(\s*description\s+of\s+(?:the\s+)?class(?:es)?\s+of\s+securit", re.I
)
#: The heading line above the issuer block (`Commission File Number 001-39273`).
_FORM25_FILE_NUMBER = re.compile(r"file\s+n(?:o|umber)\.?\s*:?\s*[\d-]*", re.I)
#: Upper bounds of the two readings: the issuer block read back from its
#: label, and a class description (the longest seen is about 200 characters).
_FORM25_ISSUER_BLOCK_CHARS: Final = 600
_FORM25_CLASS_MAX_CHARS: Final = 300


def _form25_html_text(text: str) -> str:
    """`text` with script and style bodies and every tag dropped, entities
    unescaped and whitespace (no-break spaces too) collapsed to one space.
    An unclosed script or style consumes the remaining document. Each scan
    resumes after the preceding match, so malformed input stays linear."""
    opener = re.compile(r"(?is)<(script|style)\b[^<>]*>")
    closes = {
        "script": re.compile(r"(?is)</script\s*>"),
        "style": re.compile(r"(?is)</style\s*>"),
    }
    parts: list[str] = []
    start = 0
    while match := opener.search(text, start):
        parts.append(text[start : match.start()])
        close = closes[match.group(1).lower()].search(text, match.end())
        if close is None:
            start = len(text)
            break
        start = close.end()
    parts.append(text[start:])
    plain = " ".join(parts)
    plain = re.sub(r"(?is)<[^<>]*>", " ", plain)
    return " ".join(html.unescape(plain).replace("\xa0", " ").split())


@_fail_closed
def parse_delisting_html(
    html_text: str, *, cik: str, form: str, accession: str, accepted_at: datetime
) -> DelistingFiling:
    """An issuer's HTML Form 25 or 25/A (#3084): the class description and
    the exchange removing it, as the printed form lays them out, known at
    `accepted_at`. The form states no CIK, so `cik` is the filer the index
    lists it under (an issuer files its own; the caller passes only an
    accession one CIK holds). `effective_on` is left to the store's Rule
    12d2-2 default, as for `parse_delisting`.

    Nothing is guessed (#609 D1): a document missing the issuer, address or
    class label, an issuer block naming no known exchange or two different
    ones, or an empty or overlong class description raises `ValueError`: no
    row is written (the source counts and remembers it as unread, #3084)."""
    if form not in HTML_DELISTING_FORMS:
        raise ValueError(f"{accession}: not an issuer Form 25: {form!r}")
    accepted_at = ensure_tz_aware_utc(accepted_at, field_name="accepted_at")
    text = _form25_html_text(html_text)
    issuer = _FORM25_ISSUER_LABEL.search(text)
    described = _FORM25_CLASS_LABEL.search(text, issuer.end()) if issuer else None
    if issuer is None or described is None:
        raise ValueError(f"{accession}: {form} is not the Form 25 layout (labels not found)")

    block = text[max(0, issuer.start() - _FORM25_ISSUER_BLOCK_CHARS) : issuer.start()]
    headings = list(_FORM25_FILE_NUMBER.finditer(block))
    if headings:
        block = block[headings[-1].end() :]
    codes = {match.lastgroup for match in _FORM25_HTML_EXCHANGE.finditer(block) if match.lastgroup}
    if len(codes) != 1 or "OTHER" in codes:
        found = ", ".join(sorted(codes)) or "none"
        raise ValueError(
            f"{accession}: {form} names no single exchange above its issuer label ({found}); "
            "the exchange is not guessed, so the notice is not recorded"
        )

    addresses = list(_FORM25_ADDRESS_LABEL.finditer(text, issuer.end(), described.start()))
    if not addresses:
        raise ValueError(f"{accession}: {form} is not the Form 25 layout (no address label)")
    class_title = text[addresses[-1].end() : described.start()].strip(" ,;:")
    if not re.search(r"[A-Za-z]", class_title) or len(class_title) > _FORM25_CLASS_MAX_CHARS:
        raise ValueError(
            f"{accession}: {form} names no class of security above its description label; "
            "the class is not guessed, so the notice is not recorded"
        )
    return DelistingFiling(
        cik=_cik(cik),
        form=form,
        class_title=class_title,
        exchange=codes.pop(),
        accession=accession,
        accepted_at=accepted_at,
    )


#: The 8-K items that can evidence why a listing ended (spec amendment 2026-10-30,
#: #2670 req 1; plan T327): 1.03 bankruptcy or receivership, 2.01 completion of an
#: acquisition, 3.01 notice of delisting. `filing_events` already stores every
#: 8-K's `items` string verbatim (T164), so this is the whole item coverage the
#: reason read needs; it is a read-side selection, not a second feed.
REASON_8K_ITEMS: Final = ("1.03", "2.01", "3.01")


def eightk_item_codes(items: str) -> frozenset[str]:
    """The item codes of a verbatim `items` string (`"2.02,9.01"`), whitespace
    dropped, so `2.01` never matches `12.01`. A blank string lists none."""
    return frozenset(code.strip() for code in items.split(",") if code.strip())


def normalise_rule_provision(raw: str) -> str | None:
    """A Form 25's `ruleProvision` with spaces, `Rule` and the `17 CFR 240.`
    prefix dropped (`17 CFR 240.12d2-2(a)(2)` -> `12d2-2(a)(2)`), as the
    departure corpus normalises it; `None` when blank."""
    compact = re.sub(r"\s+", "", raw)
    compact = re.sub(r"(?i)rule", "", compact)
    compact = re.sub(r"(?i)^(17CFR)?(240\.)?", "", compact)
    return compact or None


@dataclass(frozen=True)
class Form25Evidence:
    """What a Form 25 or 25-NSE says about why a class is removed, as its own
    filing states it, known at the filing's `accepted_at` (plan T327): the
    Rule 12d2-2 provision of the notification and, when a notice exhibit was
    read, its text. Either may be absent; neither is guessed."""

    cik: str
    form: str
    class_title: str
    exchange: str
    accession: str
    accepted_at: datetime
    provision: str | None
    notice_text: str | None = None

    def __post_init__(self) -> None:
        ensure_tz_aware_utc(self.accepted_at, field_name="accepted_at")


@_fail_closed
def parse_form25_evidence(
    xml_text: str,
    *,
    form: str,
    accession: str,
    accepted_at: datetime,
    notice_text: str | None = None,
) -> Form25Evidence:
    """The reason evidence of a Form 25 or 25-NSE primary document: the same
    issuer, class and exchange `parse_delisting` reads (so the evidence joins
    its episode) plus the normalised `ruleProvision`. A blank provision is
    `None`. `notice_text` is the exhibit text when the caller read one."""
    parsed = parse_delisting(xml_text, form=form, accession=accession, accepted_at=accepted_at)
    root = ET.fromstring(xml_text)
    raw = root.findtext("ruleProvision") or ""
    return Form25Evidence(
        cik=parsed.cik,
        form=parsed.form,
        class_title=parsed.class_title,
        exchange=parsed.exchange,
        accession=accession,
        accepted_at=parsed.accepted_at,
        provision=normalise_rule_provision(raw),
        notice_text=notice_text,
    )


# --- filing-name listings (T184, #1597, spec amendment 2026-10-12) -----------
#
# A security's name as its own filing spells it, for the years before any
# cover page tags it: the XBRL instance document's file-name prefix of a
# 10-K, a Nasdaq Form 25's exhibit file name, and the Section 12(b) table
# in a 10-K's primary document. This section holds the pure parsers only.
# T184b's fetch layer answers the requests, keeps the extract (names,
# prefix, class/exchange pairs) in a per-CIK cache and stamps it; T184c's
# rule confirms a reading against the same filing's cover page before the
# store may write a row. Switched by `edgar.filename_listings` (off by
# default), so nothing here runs in an ordinary ingest.

#: An XBRL instance document's file name, as a filing's `index.json` lists
#: it: the Filer Manual's `<prefix>-YYYYMMDD>.xml`, the same name in a
#: `_htm` spelling, or a primary-document-derived `<prefix>_htm.xml`
#: instance. A linkbase (`_cal`, `_def`, `_lab`, `_pre`) is never an
#: instance, and neither is any other `<...>.xml` of the submission.
_INSTANCE_DATED = re.compile(r"^(?P<prefix>\S+)-(?P<date>\d{8})(?P<variant>_[A-Za-z0-9]+)?\.xml\Z")
_INSTANCE_UNDATED = re.compile(r"^(?P<prefix>\S+)_htm\.xml\Z")
#: The variant suffixes an instance carries: `_htm` (the primary document
#: is the inline XBRL one). The linkbase suffixes are never one of these.
_INSTANCE_VARIANTS = frozenset({"htm"})

#: The Nasdaq Form 25 exhibit file names carrying the subject company's
#: ticker (#1597: 464 of 467 Nasdaq notices carry one). A notice whose
#: listing names neither (`ruleprovisionnotice.htm`, every NYSE-family
#: notice) reads no ticker.
_FORM25_TICKER_SUFFIXES = (
    re.compile(r"^(?P<ticker>[^-]+)-form25\.txt\Z", re.IGNORECASE),
    re.compile(r"^(?P<ticker>.+)delistreason\.txt\Z", re.IGNORECASE),
)

#: The Section 12(b) heading of a cover page, in any of its spellings
#: ("Securities registered pursuant to Section 12(b) of the Act:").
_12B_HEADING = re.compile(r"section\s*12\s*\(\s*b\s*\)", re.IGNORECASE)
#: The Section 12(g) heading, which always follows the 12(b) block of a
#: standard cover page and ends it.
_12G_HEADING = re.compile(r"section\s*12\s*\(\s*g\s*\)", re.IGNORECASE)
#: What a cover page writes for a section that registers no security at
#: all: "Securities registered pursuant to Section 12(b) of the Act: None".
#: A heading that says so has no table to read -- the table below it belongs
#: to the section after it, and its venue would name the wrong exchange.
_NONE_STATEMENT = re.compile(
    r"(?:\A|[:\s])(?:none|n/?a|not\s+applicable)[.,;]?(?:\s|\Z)", re.IGNORECASE
)
#: Venue spellings an untagged Section 12(b) table writes that
#: `_EXCHANGES`' exact-name table does not carry (#1597): the article the
#: dei `SecurityExchangeName` codes and the Form 25 notices drop, and
#: Nasdaq's own tier names for its one listing venue. Applied here, before
#: `normalize_exchange`, so the cover pages and the Forms 25 keep reading
#: `_EXCHANGES` alone and their rows move with nothing.
_COVER_12B_LEADING_ARTICLE = re.compile(r"\ATHE\s+", re.IGNORECASE)
_COVER_12B_TRAILING_PARENTHETICAL = re.compile(r"\s*\([^()]*\)\s*\Z")
_COVER_12B_NASDAQ_TIERS = frozenset(
    {
        "NASDAQ GLOBAL SELECT MARKET",
        "NASDAQ GLOBAL MARKET",
        "NASDAQ CAPITAL MARKET",
        "NASDAQ NATIONAL MARKET",
    }
)
#: Markers standing in for the table structure while the cover page's text
#: is reduced to rows and cells: a `</td>`/`</th>` ends a cell, a `</tr>`
#: ends a row and a `</table>` ends the table. ASCII control characters
#: cannot occur in a document's text, so no cell or heading can be confused
#: with one; a `<table>` and a `<br>` are plain line breaks (a table starts
#: a line, and a marker left in a cell's text would read as a class title).
_CELL_END = "\x00"
_ROW_END = "\x01"
_TABLE_END = "\x02"
#: A table's heading and rows, as `</td>`/`</th>`-separated cells; the
#: no-table spelling writes the same columns after runs of spaces.
_ROW_END_PATTERN = re.compile(re.escape(_ROW_END))
_CELL_END_PATTERN = re.compile(re.escape(_CELL_END))
_SPACE_COLUMNS = re.compile(r"\s{2,}")
#: A blank line in the reduced text, which ends a heading's block when no
#: table follows it.
_BLANK_LINE = re.compile(r"\n[^\S\n]*\n")


def _instance_prefix_of(name: str) -> str | None:
    """`name`'s instance prefix when `name` is an XBRL instance document."""
    match = _INSTANCE_DATED.match(name)
    if match is not None:
        variant = (match["variant"] or "").lstrip("_")
        return match["prefix"] if not variant or variant in _INSTANCE_VARIANTS else None
    undated = _INSTANCE_UNDATED.match(name)
    return undated["prefix"] if undated is not None else None


def instance_prefix(names: Iterable[str]) -> str | None:
    """The XBRL instance document's file-name prefix in a filing's
    `index.json` listing (#1597, spec amendment 2026-10-12).

    Ticker or abbreviation for a filer that names the instance after its
    ticker (`jci-20160630.xml` -> `jci`); a primary-document-derived name
    otherwise (`a10-k20199282019_htm.xml`), which amendment #844's symbol
    rule then reads or refuses. `None` when the listing names no instance
    document, and when two names are instances of **different** prefixes
    (a combined filing: which registrant's prefix a listing belongs to is
    never guessed).
    """
    prefixes = {p for name in names if (p := _instance_prefix_of(name.strip())) is not None}
    return prefixes.pop() if len(prefixes) == 1 else None


def form25_exhibit_ticker(names: Iterable[str]) -> str | None:
    """The ticker a Form 25's exhibit file names carry (#1597): Nasdaq's
    `<ticker>-form25.txt` or `<ticker>delistreason.txt`.

    `None` when the listing names no such exhibit (every NYSE-family
    notice, whose `ruleprovisionnotice.htm` carries none) and when two of
    them name different tickers."""
    tickers: set[str] = set()
    for name in names:
        stripped = name.strip()
        for suffix in _FORM25_TICKER_SUFFIXES:
            match = suffix.match(stripped)
            if match is not None:
                tickers.add(match["ticker"])
    return tickers.pop() if len(tickers) == 1 else None


def _cover_12b_code(name: str) -> str | None:
    """The exchange code one 12(b) cell names, or `None` when it names none.

    A header cell, a `None`/`N/A` cell and a venue outside `_EXCHANGES`
    (its slug) all name no exchange, so a row's blank or unknown cell drops
    the row instead of writing a names-nothing exchange. The spelling of a
    venue is the filer's own, so a leading article and Nasdaq's tier names
    (with or without the tier written in parentheses beside the venue) are
    mapped before `normalize_exchange`, whose table stays as the cover
    pages and the Forms 25 read it."""
    for reading in (name, _COVER_12B_TRAILING_PARENTHETICAL.sub("", name)):
        article_dropped = _COVER_12B_LEADING_ARTICLE.sub("", reading.strip())
        if article_dropped.upper() in _COVER_12B_NASDAQ_TIERS:
            article_dropped = "NASDAQ STOCK MARKET"
        code = normalize_exchange(article_dropped)
        if code in _EXCHANGE_CODES:
            return code
    return None


def _cover_12b_row(row: str) -> tuple[tuple[str, str], ...]:
    """One table row's `(class title, exchange)` pairs, in document order.

    The exchange cell is the last filled cell and the class cell the first,
    so a row written as `(title, symbol, exchange)`, as
    `(title, exchange)` or with the titles and exchanges stacked in two
    cells all read. A row naming no exchange (a header row, a `None`
    cell) reads nothing."""
    cells = [cell for cell in _CELL_END_PATTERN.split(row) if cell.strip()]
    if len(cells) >= 2:
        titles = [line.strip() for line in cells[0].splitlines() if line.strip()]
        pairs: list[tuple[str, str]] = []
        for line in cells[-1].splitlines():
            code = _cover_12b_code(line)
            if code is not None:
                pairs.append((titles[len(pairs)] if len(pairs) < len(titles) else "", code))
        return tuple(pairs)
    for line in row.splitlines():
        parts = [part for part in _SPACE_COLUMNS.split(line.strip()) if part]
        if len(parts) >= 2:
            code = _cover_12b_code(parts[-1])
            if code is not None:
                return ((parts[0], code),)
    return ()


def _cover_12b_marks(text: str) -> str:
    """`text` with every other tag dropped, each `</td>`/`</th>`, `</tr>` and
    `</table>` replaced by its structural marker and every other block or
    line tag by a line break, entities unescaped. A cell holding several
    stacked classes keeps one class per line, so the stacked shape reads.

    The two patterns that can start anywhere stop at the next `<`
    (`<table`, and the catch-all that drops the tags no marker names): the
    text is filer-written, and a tag pattern free to scan past a `<` costs
    the document's whole length at every unclosed `<` it meets, which makes
    one mangled 4 MB document quadratic in its own length. The others name
    their tag outright, so their scan stops at the tag's first character."""
    marks = re.sub(r"(?is)</\s*(td|th)\s*>", _CELL_END, text)
    marks = re.sub(r"(?is)</\s*tr\s*>", _ROW_END, marks)
    marks = re.sub(r"(?is)<\s*/\s*table\s*>", _TABLE_END, marks)
    marks = re.sub(r"(?is)<table\b[^<>]*>?", "\n", marks)
    marks = re.sub(r"(?is)<br\s*/?>", "\n", marks)
    marks = re.sub(r"(?is)</\s*(div|p|li)\s*>", "\n", marks)
    return html.unescape(re.sub(r"(?is)<[^<>]*>", "", marks)).replace("\xa0", " ")


def cover_12b_exchanges(text: str, *, max_bytes: int) -> tuple[tuple[str, str], ...]:
    """The classes and exchanges a primary document's Section 12(b) table
    names (#1597, spec amendment 2026-10-12): `(class title, exchange
    code)` pairs in document order, each exchange read by the same
    `normalize_exchange` the cover pages and Forms 25 use, so a Form 25
    reading matches it.

    A document with no 12(b) heading (12(g) only), one whose table names
    no exchange and one with no table inside `max_bytes` all return `()`;
    the fetch layer (T184b) counts that as `no_exchange` rather than
    writing a row. `max_bytes` is `edgar.filename_document_max_bytes` and
    is required: the read stops at the table, or at the cap, so a heading
    whose table starts beyond it reads nothing, and a caller that forgets
    the cap asks for one rather than reading a document unbounded. There
    is deliberately no way to read the whole document.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise TypeError(f"max_bytes must be a non-negative int of bytes, got {max_bytes!r}")
    # Character slices before bytes: every character is at least one byte,
    # so the cap bounds the work as well as the read.
    body = text[:max_bytes].encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
    marks = _cover_12b_marks(body)
    heading = _12B_HEADING.search(marks)
    if heading is None:
        return ()
    from_here = heading.end()
    # The heading is a label: its block starts at the end of the row, the
    # cell or the line it shares with the table below, so a heading written
    # inside the table's own first row never reads as a class title and the
    # table's own first row still does.
    breaks = [
        position
        for position in (
            marks.find("\n", from_here),
            marks.find(_CELL_END, from_here),
            marks.find(_ROW_END, from_here),
        )
        if position != -1
    ]
    # What the heading's own line or cell says next: a cover page that
    # registers nothing under 12(b) writes none there, and its block ends
    # before it starts. The table below belongs to another section and its
    # venue would name the wrong exchange.
    if _NONE_STATEMENT.search(marks[from_here : min(breaks)] if breaks else ""):
        return ()
    if not breaks:
        return ()
    block_start = min(breaks) + 1
    block = marks[block_start:]
    ends = []
    table_end = block.find(_TABLE_END)
    if table_end != -1:
        ends.append(table_end)
    twelve_g = _12G_HEADING.search(marks, from_here)
    if twelve_g is not None:
        ends.append(twelve_g.start() - block_start)
    if table_end == -1:
        # No table follows, or the heading's block is written as text: it
        # ends at the next registration section or at a blank line, never
        # further into the document.
        blank = _BLANK_LINE.search(block)
        if blank is not None:
            ends.append(blank.start())
    return tuple(
        pair
        for row in _ROW_END_PATTERN.split(block[: min(ends)] if ends else block)
        for pair in _cover_12b_row(row)
    )


# --- SEC Financial Statement and Notes data sets (T11c) ---------------------
#
# `sub.tsv`, `num.tsv`, `txt.tsv` and `dim.tsv` of one FSN period zip, read
# by the caller with DuckDB `read_csv(..., delim='\t', header=true,
# all_varchar=true, quote='')` and passed here as row mappings already
# filtered to the four `dei` cover-page tags. Records carry **no**
# timestamp: `sub.accepted`, `filed` and `period` are never read (module
# docstring "known_at"); T11d stamps these at read time from the
# submissions acceptance cache.

_FSN_LISTING_TAGS = frozenset({"Security12bTitle", "TradingSymbol", "SecurityExchangeName"})
_FSN_CLASS_AXIS = "ClassOfStock"
#: `dei:EntityListingsExchangeAxis` as FSN's `dim.segments` spells it (prefix
#: and `Axis` dropped), pinned from a real row (2025_10 `dim.tsv`, #1541):
#: `0x1dc0af108c94fa3ada3018ad13966aeb  EntityListingsExchange=XNAS;`
_FSN_EXCHANGE_AXIS = "EntityListingsExchange"
#: `us-gaap:CapitalUnitsByClassAxis` as FSN spells it (prefix and `Axis`
#: dropped): a class axis only under `edgar.cover_split_contexts` (#1651).
_FSN_CAPITAL_UNITS_AXIS = "CapitalUnitsByClass"
#: `us-gaap:StatementEquityComponentsAxis` as FSN spells it: FSN drops the
#: `Statement` prefix as it does for `ClassOfStock`, pinned from NiSource's
#: real 2021q2 rows (`EquityComponents=CommonStock;`, #1682 T193).
_FSN_EQUITY_COMPONENTS_AXIS = "EquityComponents"


@dataclass(frozen=True)
class FsnShare:
    """One `EntityCommonStockSharesOutstanding` fact from an FSN `num.tsv` row.

    `as_of_date` is FSN's `ddate`, which FSN **rounds to the nearest month
    end**: Alphabet's cover date 2026-01-28 arrives as 2026-01-31, Apple's
    2025-10-17 as 2025-10-31 (recorded fixtures, #224). It is not the cover's
    own date, it can fall after the filing's acceptance, and it is never a
    `known_at`; T11e decides how FSN shares are dated and de-duplicated.
    When a filing reports a member's count at several ddates, only the
    latest is kept (#609 F1); `facts()` still caps it at the acceptance
    date."""

    class_member: str
    value: float
    as_of_date: date


@dataclass(frozen=True)
class FsnFiling:
    """One accession's cover facts and SIC from the FSN data sets, unstamped."""

    accession: str
    cik: str
    form: str
    sic: int | None
    listings: tuple[CoverListing, ...]
    shares: tuple[FsnShare, ...]
    #: Listings with a trading symbol but no title or exchange, skipped
    #: (owner decision 2026-09-26, #224): the filing's SIC, shares and complete
    #: listings are kept rather than failing the whole accession.
    incomplete_listings: int = 0
    #: Exchange-axis listing groups whose member MIC names another exchange
    #: than their `SecurityExchangeName` (#1541): counted, the value written.
    #: Always 0 unless parsed with `exchange_axis=True`.
    exchange_axis_mismatch: int = 0
    #: `dei:TradingSymbol` values reported with no `SecurityExchangeName`
    #: (#1597, spec amendment 2026-10-12): the same filing's symbol-only
    #: tag, kept for a filename-listing reading to confirm against. Such a
    #: tag never becomes a `filing` listing row and never changes
    #: `listings` or `incomplete_listings`.
    symbol_only: tuple[str, ...] = ()


@dataclass(frozen=True)
class FsnFailure:
    """An accession whose FSN rows did not parse.

    `error_class` is the underlying exception's type name (`KeyError`,
    `ValueError`, ...): `_fail_closed` chains the original exception as
    `__cause__`, so a malformed-payload error (e.g. a missing column) keeps
    its own class name rather than collapsing to `ValueError` (T11f's
    per-`(error class, base form)` failure-policy grouping needs it)."""

    accession: str
    error: str
    error_class: str


@dataclass(frozen=True)
class FsnParse:
    records: tuple[FsnFiling, ...]
    failures: tuple[FsnFailure, ...]


_CLASS_LETTER_NO_SPACE = re.compile(r"\bClass([A-Z])\b")


def restore_class_letter_space(title: str) -> str:
    """`title` with the space put back between `Class` and a single class
    letter. FSN drops the filing's non-breaking space, so Alphabet's
    `Class&#160;A Common Stock` arrives as `ClassA Common Stock` (recorded
    2026_02, #224), which ingest's class-letter rule would not match. Pure;
    other lost NBSPs are left as FSN gives them."""
    return _CLASS_LETTER_NO_SPACE.sub(r"Class \1", title)


def _fsn_title_key(title: str) -> str:
    """`title` with the class-letter space restored and all whitespace
    removed: two FSN copies of one title that differ only by a dropped
    non-breaking space ("ClassA" / "Class A", "No ParValue" / "No Par
    Value", #609 F4) have the same key."""
    return "".join(restore_class_letter_space(title).split())


def _fsn_spaced_title(first: str, second: str) -> str:
    """Of two titles with the same `_fsn_title_key`, the one that kept its
    spaces (the longer once whitespace runs are collapsed), whatever their
    order; a tie keeps the larger string, so the result never depends on
    row order."""
    candidates = (" ".join(restore_class_letter_space(t).split()) for t in (first, second))
    return max(candidates, key=lambda t: (len(t), t))


def _fsn_segments(
    raw: str, *, exchange_axis: bool = False, split_contexts: bool = False
) -> dict[str, str] | None:
    """`dim.segments` (e.g. `"ClassOfStock=CommonClassA;"`) to `{axis:
    member}`, or `None` if it names any axis other than `ClassOfStock` (and,
    with `exchange_axis`, `EntityListingsExchange`, #1541; with
    `split_contexts`, `CapitalUnitsByClass` and `EquityComponents`, but
    never two class axes at once)."""
    pairs: dict[str, str] = {}
    for part in raw.split(";"):
        part = part.strip()
        if not part:
            continue
        axis, _, member = part.partition("=")
        pairs[axis.strip()] = member.strip()
    class_axes = (
        {_FSN_CLASS_AXIS, _FSN_CAPITAL_UNITS_AXIS, _FSN_EQUITY_COMPONENTS_AXIS}
        if split_contexts
        else {_FSN_CLASS_AXIS}
    )
    allowed = class_axes | ({_FSN_EXCHANGE_AXIS} if exchange_axis else set())
    if set(pairs) - allowed or len(class_axes & set(pairs)) > 1:
        return None
    return pairs


def _fsn_ddate(value: str) -> date:
    text = value.strip()
    if len(text) != 8 or not text.isdigit():
        raise ValueError(f"malformed ddate: {value!r}")
    return date(int(text[:4]), int(text[4:6]), int(text[6:8]))


def _fsn_is_coreg(row: Mapping[str, str]) -> bool:
    return bool((row.get("coreg") or "").strip())


def _fsn_class_member(
    row: Mapping[str, str],
    dim_segments: Mapping[str, str],
    *,
    exchange_axis: bool = False,
    split_contexts: bool = False,
) -> tuple[str, str, str] | None:
    """The row's (class axis, class member, exchange member): empty when `dimn` is
    `0` (undimensioned), or `None` when the row should be excluded (an axis
    outside the allowed set, or a `dimh` with no matching `dim.tsv` row).
    The exchange member is `""` unless `exchange_axis` (#1541) lets an
    `EntityListingsExchange` segment in."""
    dimn = (row.get("dimn") or "0").strip()
    if dimn in ("", "0"):
        return "", "", ""
    segments_raw = dim_segments.get((row.get("dimh") or "").strip())
    if segments_raw is None:
        return None
    # An invalid byte or a tab `_fsn_rows` replaced (#498), anywhere in a
    # ClassOfStock segment (or, under `exchange_axis`, an exchange segment,
    # #1541): beside the axis key it would read as another axis and drop the
    # class silently, so the accession fails instead.
    guarded = (_FSN_CLASS_AXIS, _FSN_EXCHANGE_AXIS) if exchange_axis else (_FSN_CLASS_AXIS,)
    if split_contexts:
        guarded = (*guarded, _FSN_CAPITAL_UNITS_AXIS, _FSN_EQUITY_COMPONENTS_AXIS)
    if "\ufffd" in segments_raw and any(axis in segments_raw for axis in guarded):
        raise ValueError(
            f"{row.get('adsh', '')}: undecodable byte or embedded tab in "
            f"segments {segments_raw[:60]!r}"
        )
    segments = _fsn_segments(
        segments_raw, exchange_axis=exchange_axis, split_contexts=split_contexts
    )
    if segments is None:
        return None
    axis = next(
        (
            axis
            for axis in (_FSN_CLASS_AXIS, _FSN_CAPITAL_UNITS_AXIS, _FSN_EQUITY_COMPONENTS_AXIS)
            if axis in segments
        ),
        "",
    )
    return (
        axis,
        normalize_class_member(segments.get(axis, "")),
        segments.get(_FSN_EXCHANGE_AXIS, ""),
    )


@_fail_closed
def _parse_one_fsn_filing(
    accession: str,
    sub_row: Mapping[str, str],
    num_rows: Sequence[Mapping[str, str]],
    txt_rows: Sequence[Mapping[str, str]],
    dim_segments: Mapping[str, str],
    exchange_axis: bool = False,
    split_contexts: bool = False,
) -> FsnFiling:
    raw_cik = str(sub_row["cik"]).strip()
    if not re.fullmatch(r"\d{1,10}", raw_cik):  # it names a cache file downstream
        raise ValueError(f"{accession}: malformed CIK {raw_cik[:20]!r}")
    cik = _cik(raw_cik)
    form = str(sub_row["form"])
    sic_raw = (sub_row.get("sic") or "").strip()
    sic = int(sic_raw) if sic_raw else None

    # Keyed by (class axis, member, exchange member) (#1541, #1675): one class on two
    # exchanges is two groups, never two values for `SecurityExchangeName`.
    # Without `exchange_axis` the exchange member is always "".
    groups: dict[tuple[str, str, str], dict[str, str]] = {}
    for row in txt_rows:
        tag = row.get("tag")
        if tag not in _FSN_LISTING_TAGS or _fsn_is_coreg(row):
            continue
        dims = _fsn_class_member(
            row, dim_segments, exchange_axis=exchange_axis, split_contexts=split_contexts
        )
        if dims is None:
            continue
        member = dims[1]
        value = row.get("value") or ""
        if tag == "TradingSymbol":
            value = _trading_symbol(value)
            if not value:
                continue  # quote-only text is no symbol, never an empty ticker
        group = groups.setdefault(dims, {})
        if "\ufffd" in value:  # an invalid byte or a tab `_fsn_rows` replaced (#455, #498)
            raise ValueError(
                f"{accession}: undecodable byte or embedded tab in {tag} ({member or 'no class'})"
            )
        held = group.get(tag, value)
        if held != value:
            if tag != "Security12bTitle" or _fsn_title_key(held) != _fsn_title_key(value):
                # fail closed, as parse_cover_page does
                raise ValueError(f"{accession}: two values for {tag} ({member or 'no class'})")
            value = _fsn_spaced_title(held, value)  # FSN dropped a space in one copy (#609 F4)
        group[tag] = value

    listings: list[CoverListing] = []
    incomplete = mismatched = 0
    symbol_only: set[str] = set()
    class_titles: dict[tuple[str, str], set[str]] = {}
    class_symbols: dict[tuple[str, str], set[str]] = {}
    class_has_exchange: set[tuple[str, str]] = set()
    for (axis, member, _), group in groups.items():
        class_key = (axis, member)
        if "Security12bTitle" in group:
            class_titles.setdefault(class_key, set()).add(group["Security12bTitle"])
        if "TradingSymbol" in group:
            class_symbols.setdefault(class_key, set()).add(group["TradingSymbol"])
        if "SecurityExchangeName" in group:
            class_has_exchange.add(class_key)
    # T193: a unit, note, warrant or right class is never joined (`joinable_title`).
    unjoinable = {k for k, titles in class_titles.items() if not all(map(joinable_title, titles))}
    for (axis, member, exchange_member), group in groups.items():
        class_key = (axis, member)
        title, symbol = group.get("Security12bTitle"), group.get("TradingSymbol")
        exchange = group.get("SecurityExchangeName")
        if (
            split_contexts
            and len(class_titles.get(class_key, ())) <= 1
            and len(class_symbols.get(class_key, ())) <= 1
            and class_key not in unjoinable
        ):
            # #1651, as parse_cover_page: the class's title and symbol are its
            # own wherever its rows put them; a group with no exchange of its
            # own is covered by a sibling that has one.
            [title, *_] = class_titles.get(class_key) or [title]
            [symbol, *_] = class_symbols.get(class_key) or [symbol]
            if exchange is None and class_key in class_has_exchange:
                continue
        if symbol is None:
            continue  # notes and other classes with no trading symbol
        if title is None or exchange is None:
            incomplete += 1  # skipped and counted, not a failure (owner, #224)
            if exchange is None:
                symbol_only.add(symbol)  # the symbol-only tag (#1597), never a row
            continue
        code = normalize_exchange(exchange)
        if exchange_member and _exchange_axis_mismatch(exchange_member, code):
            mismatched += 1  # counted; the value wins (#1541 open question 1)
        listing = CoverListing(restore_class_letter_space(title), symbol, code)
        if split_contexts and listing in listings:
            continue  # one listing per distinct exchange (#1651)
        listings.append(listing)

    # member -> ddate -> value. A filing may report its share count at several
    # ddates (a prior year-end beside the cover date, #609 F1): every ddate is
    # checked, and the latest is kept per member.
    dated: dict[str, dict[date, float]] = {}
    for row in num_rows:
        if row.get("tag") != _SHARES_CONCEPT or _fsn_is_coreg(row):
            continue
        dims = _fsn_class_member(
            row, dim_segments, exchange_axis=exchange_axis, split_contexts=split_contexts
        )
        if dims is None:
            continue
        if split_contexts and dims[0] in (
            _FSN_CAPITAL_UNITS_AXIS,
            _FSN_EQUITY_COMPONENTS_AXIS,
        ):
            continue  # these axes' share counts are not common totals
        member = dims[1]  # an exchange-axis count is its class's (#1541)
        raw_value = row.get("value")
        if raw_value is None or not str(raw_value).strip():
            continue  # FSN's NULL: an `xsi:nil` fact reports no count (#609 F3)
        ddate, count = _fsn_ddate(row["ddate"]), float(Decimal(raw_value))
        # Fail closed: nothing in the rows read picks one of two counts (#609 F2).
        if dated.setdefault(member, {}).setdefault(ddate, count) != count:
            raise ValueError(
                f"{accession}: two share values for {member or 'no class'} on {ddate.isoformat()}"
            )
    shares = tuple(FsnShare(m, values[max(values)], max(values)) for m, values in dated.items())

    return FsnFiling(
        accession,
        cik,
        form,
        sic,
        tuple(listings),
        shares,
        incomplete,
        mismatched,
        tuple(sorted(symbol_only)),
    )


def parse_fsn(
    sub: Iterable[Mapping[str, str]],
    num: Iterable[Mapping[str, str]],
    txt: Iterable[Mapping[str, str]],
    dim: Iterable[Mapping[str, str]],
    *,
    exchange_axis: bool = False,
    split_contexts: bool = False,
) -> FsnParse:
    """One unstamped record per accession in `sub`, from one FSN period's
    members. A `num`/`txt` row carrying a non-null `coreg`, or naming any
    axis other than `ClassOfStock`, is excluded exactly as `parse_cover_page`
    skips other axes. An accession whose rows do not parse yields one
    failure; every other accession still parses (never raises for one bad
    accession).

    With `exchange_axis` (`edgar.exchange_axis_listings`, #1541) a row whose
    segments name `EntityListingsExchange`, alone or beside `ClassOfStock`,
    is read too: listings group by (class member, exchange member), the
    exchange written is still the `SecurityExchangeName` value (a member MIC
    naming another venue is counted in `exchange_axis_mismatch`), a shares
    row keeps its class member, and an undecodable byte in an exchange
    segment fails the accession. With it off (the default) the parse is
    today's.

    With `split_contexts` (`edgar.cover_split_contexts`, #1651) `parse_fsn`
    reads what `parse_cover_page` reads under it: `CapitalUnitsByClass` and
    `EquityComponents` are class axes (shares rows on both stay
    unread), and a class's title, symbol and
    exchange are merged across its (class, exchange) groups when the class
    names at most one title and one symbol and that title is
    `joinable_title` (#1682 T193), else one listing per group. FSN spells
    the equity-components axis `EquityComponents` (its `Statement` prefix
    dropped, as for `ClassOfStock`)."""
    dim_segments = {str(row["dimhash"]): str(row["segments"]) for row in dim}
    num_by_adsh: dict[str, list[Mapping[str, str]]] = {}
    for row in num:
        num_by_adsh.setdefault(str(row["adsh"]), []).append(row)
    txt_by_adsh: dict[str, list[Mapping[str, str]]] = {}
    for row in txt:
        txt_by_adsh.setdefault(str(row["adsh"]), []).append(row)

    records: list[FsnFiling] = []
    failures: list[FsnFailure] = []
    for sub_row in sub:
        accession = str(sub_row["adsh"])
        try:
            records.append(
                _parse_one_fsn_filing(
                    accession,
                    sub_row,
                    num_by_adsh.get(accession, []),
                    txt_by_adsh.get(accession, []),
                    dim_segments,
                    exchange_axis,
                    split_contexts,
                )
            )
        except ValueError as error:
            error_class = (
                type(error.__cause__).__name__ if error.__cause__ else type(error).__name__
            )
            failures.append(FsnFailure(accession, str(error), error_class))
    return FsnParse(tuple(records), tuple(failures))
