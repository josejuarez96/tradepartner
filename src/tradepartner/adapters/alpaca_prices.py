"""Alpaca `PriceSource`: pure parsers over raw `alpaca_raw` payloads, plus a
thin adapter wiring them to the raw client (spec req 6, plan T12).

**Resolution through the master.** Alpaca keys everything by symbol; the
store keys by `security_id` (spec req 3: adapters never resolve by bare
ticker). `ListingResolver` maps `(ticker, session)` to the security whose
listing carried that ticker on that session, from the master's `listings`
rows (`security_id`, `ticker`, `valid_from`, `class_title`):

- a security holds a ticker from a listing's `valid_from` until its next
  listing with a different ticker (a ticker change), so one security has
  one span per ticker it traded under;
- only equity classes hold tickers (#735). A span with a listing under a
  placeholder ticker (`is_placeholder_ticker`: '', 'N/A', 'None', '-',
  ...) or of a non-equity class (`store.classify.listing_kind`: notes,
  preferred, warrants, rights, units, from the row's own class title, else
  its ticker suffix) holds nothing; its first row still ends the security's
  previous span. A non-equity span still **shadows** another company's
  older span from its own start (the ticker resolves to nothing rather than
  back to the older company), but never its own company's, so a company's
  notes listed under its common ticker never take or hide it;
- an equity row whose ticker is no symbol even in Alpaca's form
  (`alpaca_symbol`: `New York Stock Exchange`, `F&G`, `PTN1`) never ends
  its security's span (#844): it is dropped on a day that also lists a
  readable equity ticker of the security, else read as the ticker of the
  security's last row before it when that is a readable equity row
  (Vulcan's 10-Qs naming the exchange for `VMC`), and a delisting of its
  listing ends that span under the rule below. As its first row, or after
  a placeholder or non-equity row, it stays as written. A footnote marker
  or bracketed exchange after a symbol (`VAL*`, `BAX (NYSE)`) is that
  symbol (`alpaca_symbol`), never a bracketed class (`HEI (A)`);
- a security listing two different tickers on equity rows of one day,
  one of them the ticker of its row just before that day (FutureFuel's
  cover page naming Ford's `F` beside its own `FF`), keeps that ticker:
  the other rows of that day are a typo and are dropped (#819). With no
  such ticker it holds neither, nor any later one, from that day: its rows
  are not assigned, and the tickers resolve as if it had never listed them;
- a span ends at its own delisting (#819): the effective day of a
  delisted (not transferred) equity listing under its ticker that is the
  span's last row (`RegistrantEvidence.delisted_listings`), never before
  the day after the Form 25's acceptance. A later row of the same
  ticker (a late cover page, a relisting, a reorganized security's new
  row) means the security went on trading, and the span runs on, unless
  the line had stopped (#847): a last bar before the delisting's effective
  day and more than `master.transfer_window_sessions` sessions without a
  bar between it and that row (a cover page filed for debt after going
  private) ends the span as if the listing were its last row. A last bar
  on or after the effective day means the line traded through the
  delisting, so a later gap is a hole in the store, never a stop (#943,
  Seagate's 2010 redomicile). An id on `alpaca.accepted_relistings` (#943,
  the owner's genuine long-gap relistings) is never cut at a stopped line.
  From
  that day the ticker resolves to nothing until another span starts: it
  never falls back to an older company's span, and a reused ticker never
  prices the delisted security. Only a span that still holds the ticker
  after the class and registrant rules below shadows anything by ending;
- a ticker reused by another company belongs to whichever span started
  most recently on or before the session, so an old company's bars stop
  resolving once the new company's listing starts;
- within one company (one CIK: ids `<cik>` and `<cik>:<class>`) the
  class that held a ticker first keeps it: a span starting while another
  class of the company already holds the ticker never holds it, not even
  after that class moves on (a Class B listed under the Class A's ticker);
  it shadows other companies like a non-equity span;
- a security's own rows naming two tickers on one day, none held before,
  are decided by the later filing (`known_at`) when the stamps differ
  (#3291, Aeva's IPV then AEVA); a tie or an unstamped row stays a pair;
- two spans of one ticker starting on the same day, of two securities,
  are **ambiguous**: the ticker resolves to nothing while they are the
  latest, and the run goes on. Not so a repair successor (`<cik>@<date>`)
  and its own company's span (#874): that is the predecessor's copy of the
  successor's row, so the predecessor's span is dropped before rules 3
  and 6 (the contested rule still sees it) and the successor holds the
  ticker, also over an older successor of the company;
- a span is **contested** when its ticker is later taken by another
  security that arrived at it through a rename (Roundhill's `META` ETF,
  then Facebook's `FB` -> `META`). Alpaca serves a renamed company's
  history under its new symbol as well (#104), so rows under that ticker
  on the old holder's dates may be the renamed company's. They resolve to
  nothing and are reported, never assigned; `contested_spans` lists them.
  Only a span still live when the renamer's span starts is contested
  (#1696): a span that ended before it (Paramount's `PARA`, delisted in
  2025, then Banzai's `BNZI -> PARA` in 2026) is asked with `asof` inside
  its own span (**Asof per span**), and a row is kept only from the
  request made for the security it resolves to, so today's holder's
  copied history never fills it. Corporate actions, fetched without
  `asof`, still never resolve to such a span (`resolve_action`), nor does
  `holds(..., actions=True)`: it takes no action, as while contested. The
  overlap is judged on the span's end before a rule-8 hand-over cut it;
- across companies, a span that starts while another company's span of
  the ticker is live (the holder) is a **claim** unless the holder has
  left by the claimant's start (#793). `RegistrantEvidence` (from the
  store at the run) says when a holder left: the effective day of a
  delisted, not transferred, equity listing of its security, or the day
  after its company's last cover-page share count once it has filed none
  for `alpaca.registrant_quiet_days` by the run. A claim is a
  **co-registrant** when the holder has not left and the claimant
  reported the holder's share count for one date at most that many days
  before its start (a combined filing: AEP Texas listing AEP's stock): the
  holder keeps the ticker and the claimant never holds it. Any other claim
  is **disputed**: it shadows the holder until the earlier of the holder's
  span end and its leaving, then holds the ticker from that day (unless
  another span starts that same day) (MG&E listing MGE Energy's `MGEE`).
  With no evidence on the holder the newer span wins as above, and a
  holding-company successor (Xerox Holdings, NorthWestern
  Energy Group) takes the ticker from its start, its predecessor having
  left before.

**Rename lead (#843).** A span's `valid_from` is the first cover page
showing its ticker, often weeks after a ticker change, while Alpaca
serves the renamed company's bars only under the new symbol from the
change on (and copies its history onto it, #104). So when a security's
equity span under a new ticker directly follows its own assigned span
under another (a rename, neither cut by rule 7, the new span not
contested), the new ticker also *leads* to the security on sessions from
`alpaca.rename_lead_days` before the new span's start (never before the
old span's start) up to it, while `resolve` gives the ticker to no one
(`ListingResolver.lead`) and the old ticker to no other security (a reuse
the master knows of is left to #869). `parse_bars` assigns such a row
only when the security has no row (bar or placeholder) that session from
the rest of the payload: the hole closes at the old symbol's last bar,
and no session is stored twice. The mapping is the master's at the run,
as for every row; a bar's `known_at` stays its session's close.
Corporate actions take no rename lead, nor does `holds(...,
actions=True)`, the repair's action check.

**Symbol changes (#1696).** A listing row's `valid_from` can trail a
ticker change by months (no row in the store names Revvity's `RVTY` by 2026-10,
Expand Energy's first cover page naming `EXE` came 19 months after
Chesapeake's `CHK -> EXE`), past what the rename lead reaches, while
Alpaca serves the old symbol no bar after the change. With
`symbol_changes` (`repair.store_resolver`: Alpaca's name changes known at
the run, `store.asof.symbol_changes_as_of`), a change of a security from
`old` to `new` on `process_date` is followed when the security's listing
rows lag it: its last equity row before that day is under `old` and no
equity row of that day names `new`. The resolver then reads a row under
`new` (Alpaca's symbol) on `process_date`, so the span under `old` ends
there and the span under `new` starts there, under the same security;
a later cover page under `new` joins that span, and rows under `old` from
that day up to the security's next equity row under another ticker are
dropped as lagging cover pages (`_follow_changes`). Every other rule runs on the
rows so read, the rename lead included (it now ends at `process_date`).
A change whose two symbols are one Alpaca symbol (a CUSIP change) bounds
nothing; one the listings already show needs nothing; any other matches
no listing and is counted (`ResolverReport.symbol_changes_unmatched`),
never followed. A followed change whose new ticker the rules then give to
no one, or to another security, on `process_date` (another company still
holds it by a lagging row, a same-day tie, a contest) is **refused**: the
resolver is built again without it (`symbol_changes_refused`). So is one
that takes a session of its old or new ticker, up to the run's day, from
another security the listings alone give it to (a sibling class already
listing the new ticker: `MSW -> PMA` on the bare CIK while its Class A
lists `PMA`), or one that costs its own security a session of the new
ticker the listings alone give it (#1728: the span the change starts on
its day precedes another security's lagging span of the ticker and wins
the latest-start rule against the security's own later cover page, as
Alight's `WPF -> ALIT` and ContextLogic's `WISH -> LOGC` did). A refused
change leaves the listings' mapping, so it can forgo sessions only the change
would have given (its own cover page trailing it by more than
`alpaca.rename_lead_days`, a rival's span in between); it never takes one.
A change refused because another id of its issuer lists the new ticker (a
sibling class) still ends its security's equity span under the old ticker on
the process date (#3471, `ResolverReport.symbol_changes_ended`): Alpaca
serves the old symbol no bar of it after the change, so the bars a later
reuser of the symbol trades under it (AlTi's `GLBL -> ALTI` of 2023-01-04
while its Class A id lists `ALTI`, then another issuer's `GLBL` from
2024-09-17) never resolve to it. From the process date up to the sibling's
first row under the new ticker (and the old span's own end) the security holds
the new ticker, as a followed change would give it (Fortress Value's
`FVAC -> MP` of 2020-11-18, MP's class id listed from 2021-03-22), unless
the listings alone give a session of it in that window to another security
(`_window_takes`, as `_takes` refuses a followed change); from the sibling's
row on, the new ticker stays the sibling's.
A change stored on an id with no listing row known at the run (a lost id
whose rows master-retract withdrew) is carried to the one id of its issuer
(`_same_issuer`) whose last equity row before `process_date` is under `old`
(#3466: Atlantic International's `ATLN -> CIRC` sat on the retracted
`@2025-03-27` id, so the receiver `@2024-12-09` was asked for `ATLN` after
Alpaca had stopped serving it); with no such id, or two, it stays put.
Both refusal tests judge the resolver with every change applied, so another
security's change can refuse this one (#1728 follow-up). A
change known after the run is not read, so it bounds nothing at that run
(the mapping is the master's at the run, as for every row; a bar's
`known_at` stays its session's close).

**First-span lead (#974).** A security's earliest ticker-bearing cover
page comes with iXBRL cover tagging (periods ending after 2019-06-15),
often years after it started trading, and the companies snapshot
back-dates a ticker only for a survivor that still shows it; so a name
renamed since, moved to another exchange or delisted before the snapshot
has no listing, and no bar, before that cover page (META's `FB` from
2019-07-24). With `first_sessions` (per security id, the session of its
earliest `securities` row's `known_at`: `repair.store_resolver`, when
`alpaca.first_span_lead` is on), a security's **first span** (its
earliest span once placeholder spans are skipped) also *leads* to it,
under the span's ticker, on sessions from that first session up to the
span's start (`FirstSpanLead`), when the span is assigned (its rule-7 end
does not matter: a delisted name is the case to fix), not contested and
starts after the first session. A class id (`<cik>:<class>`) gets its own
`securities` row only at the cover page that first names its class, so
its own first session is its first span's start; when it is its
company's only equity id it leads from the earlier of its own and its
company's first session (#3080, `_lead_floor`: BLNK's common, a class id
because its warrants took the bare id, from its 2008 first filing, not
2021-08-13). A company with any other equity id (the bare id under an
earlier ticker, a sibling class, a repair successor) keeps the own
floor. A first span that is non-equity,
same-day, later-class, ambiguous (rule 4) or a claim means the earliest
ticker evidence is in doubt: no lead. Any other security's span of the ticker, of any kind but
placeholder, covering a session of the window means a reuse the master
knows of: the whole lead is refused and counted
(`ResolverReport.first_span_refused`). On each session the lead answers
only while `resolve` gives the ticker to no one, and two leads of either
kind on one `(ticker, session)` answer nothing (`lead`); `parse_bars`
assigns such a row only where the security has no row of its own, as for
#843. Unlike the rename lead, corporate actions take it
(`lead(..., actions=True)` answers first-span leads only, and
`parse_corporate_actions` sends a row `resolve` leaves out to it on the
session before the ex-date): there is no second symbol to serve the
action twice, and a split inside the window must adjust the bars it
belongs to. `holds(..., actions=True)` counts the first-span lead and
never the rename lead. Bars keep their session-close `known_at`; the
identity is the master's at the run, the same back-dating a
`snapshot_static` row gives a survivor, and `universe_as_of` still
excludes the name (rule 2, `not_listed`) until its listing is known.

**Rule 8: a span ends when another issuer takes its ticker (#1314).**
With `last_bar` (`repair.store_resolver`: a security's last traded Alpaca
bar in a range, known at the run), an assigned span S of T ends on the
session after its last bar L before D, the start of the first span of T
of another company (`_same_issuer` false; any non-placeholder kind) inside
S's span, when more than `handover_sessions`
(`master.transfer_window_sessions`) sessions lie strictly between L and D
and D's span is no co-registrant or disputed claim on S (rule 6 without
rule 8). From that hand-over day H the ticker resolves to nobody until D,
as after a rule-7 end; a rename lead out of S's span keeps its original
end. A new issuer's first span starting on D leads only from
`max(first session, H)`, and the #974 refusal test runs over that window
(`first_span_clipped`). `handovers` lists each window; `fill_resolve` and
`AlpacaPriceSource(fill_handovers=True)` (`--fill-holes`) land S's own
refetched bars there, never a lead's. Before the #1314 repair S's stored
bars run on to D, so nothing is cut (fail-safe).

**Asof per span (#1314).** Without `asof`, Alpaca maps a symbol to the
company that holds it today, so a reused ticker serves the later company's
history on the old company's sessions (VAL: Valspar's 2017 sessions priced
as Valaris), a smooth series the #787 jump gate cannot see. A security
asked for bars under a ticker whose latest span (of any company, shadowing
spans included) is its own and has no end shares one request without
`asof`, as before. Any other (its span ended, or another company's span of
the ticker started on or after it) is asked with `asof` set
`alpaca.asof_offset_days` after its first span of the ticker starts, kept
inside that span (`ListingResolver.asof`); securities with one `asof` day
share a request. Every request keeps only the rows on the sessions of the
securities it was made for, so today's holder's copied history never fills
an old holder's sessions. When an `asof` request has no row for a symbol,
one more `asof` request from the security's first day under it to the
window's end asks whether Alpaca knows the company at all: if it does, the
empty window stands (the company had stopped trading, a span that ends
late); if not (DAVE, AMCI, MBC, STRN, SMLR in #1314 and #1311), the symbol
falls back to the request without `asof`, as before the fix, and is named
on `resolution_summary`. Never for a span that a later renamer of another
company took the ticker after (#1696, `ListingResolver.renamed_after`):
without `asof` Alpaca serves the renamer's copied history there, the rows
the contested rule kept out before it was made time-aware; such a symbol
stores nothing and is named on `resolution_summary` too. The `asof` day
only picks the company; a bar's `known_at` stays its session's close.

**Filing-name spans (#1597).** A listing row read from a filing's own file
names (`provenance = 'filing_name'`, `store.master`) is a filing row of its
span like any other: a survivor with a `snapshot_static` row keeps one span
and resolves every session as before, so only a span all of whose rows are
`filing_name` rows (`TickerSpan.filing_name`) is new. Two counts judge those
spans on the run row, both off by default until T184e writes the rows:

- a **collision**: a wrong prefix that is another company's live symbol
  returns that company's bars under `asof`. Rule 7 ends the delister's span
  at `effective_on`, so no stored bar can show it; the raw payload can. For
  every `filing_name` span with an end that `bars` asks with `asof`,
  `_filing_name_collided` asks the symbol with the same `asof` over the
  sessions after the span's end through the window plus
  `alpaca.collision_probe_margin_sessions`, never past the run's day (once
  per span per run, cached), and calls it a
  **collision** when that holds a traded bar more than
  `master.transfer_window_sessions` XNYS sessions after the span's end. The
  verdict is the span's, not the request's — the backfill asks a month at a
  time, so a month before the span's end holds no bar past it — and a
  colliding span stores nothing of any payload, in every request that
  touches it. It is listed on the run row (`filename_collisions`, once per
  run, each as `<security_id>:<ticker>` for
  `edgar.filename_listings_refused`);
- a **dispute**: a new span can change a third security's resolution (a
  rule-6 claim, a contested span, rule 8's span lag, a #974 lead refused for
  the reuse, or a rename whose other side the span takes).
  `ResolverReport.filename_disputes` counts the sessions another security
  loses, session by session on every ticker the renames reach in either
  direction, against the resolution the same listings give without the
  `filing_name` rows, up to the run's day.

`ListingResolver.report` counts every listing and span left out by these
rules; `AlpacaPriceSource.resolution_summary` puts it on the run row.

The resolver is a key mapping built from the master, like the delisting
resolution in `store.delistings`; it never makes a record visible early,
because every record still carries its own `known_at`.

**Timing** comes only from `adapters.prices`:

- a bar for session S is known at S's close (`bar_known_at`), early close
  on a half day. The session is the New York date of the bar's timestamp,
  and a bar on a non-session raises;
- Alpaca's corporate actions carry no announcement time (#101), so every
  action is stamped at the first-seen proxy, the close of the last session
  before its ex-date (`action_first_seen_known_at`), with
  `announced_at = None`. An action resolves on that same session, the last
  one before its ex-date, so an action whose ex-date coincides with a
  ticker change belongs to the security under its old symbol.

**Extended hours.** Extended-hours prints do not move a daily bar's open
or close (free-data-terms research, row 2e), but SIP daily volume includes
them, while a bar is stamped at the 16:00 close per the spec: its volume
can hold up to four hours of later trades. Open owner question on PR #139.

**Actions window.** Alpaca filters corporate actions on `process_date`,
which can trail the ex-date by weeks (#101). `AlpacaPriceSource` asks for
actions processed up to `alpaca.actions_process_lag_days` after the end
of the ex-date window, and from the same lag before its start (in case an
action is processed before its ex-date), for the symbols held from the
session before its start (an action resolves on that session), then
filters on ex-date. An action not yet processed when its ex-date is first
queried is not returned then, so incremental ingest (T16) must re-query
ex-dates in `[today - lag, today]` on every run; an unchanged action is a
no-op under `prices.revision_of`.

**Raw closes.** `alpaca_raw.daily_bars` always asks for `adjustment=raw`
(ADR 0003 rule 1); prices here are the payload's values, unadjusted.

**Source per feed.** A bar's `source` is `alpaca_<feed>` from the payload's
`feed` key (`alpaca_sip`, `alpaca_iex`); a payload without a known feed
raises, so ingest can never mix feeds for a security unnoticed
(`tests/fixtures/README.md`). Actions are `alpaca`.

**Symbols sent (#737).** alpaca-py comma-joins every symbol into the one
`symbols=` parameter of one request and raises `APIError` for the whole
call on any error status, so one invalid symbol is taken to fail the whole
chunk (whether Alpaca's server rejects it or drops it is not established).
A master ticker is therefore sent only in Alpaca's form (`alpaca_symbol`):
trimmed of spaces and quotes, less one trailing footnote marker or
bracketed exchange (`VAL*`, `BAX (NYSE)` -> `BAX`, #844), upper-cased, and
a one-letter class suffix after `-` or `/` written with `.` (`CRD-A` ->
`CRD.A`). Anything else (`C/28`, `F&G`) is not sent, so its security gets no rows
under it, never a guessed mapping's; `last_excluded_symbols` and
`symbol_summary` name those tickers, last on `resolution_summary`'s line.
`ListingResolver` keys every listing by that form (an invalid ticker or a
placeholder as written), so the spellings of one symbol
(`META ` and `META`, `CRD-A` and `CRD.A`) are one ticker to all of its
rules, and the payload's symbols resolve as they are.

**Not returned as data, reported instead:**

- a zero-volume placeholder bar (`v == 0` and `n == 0`) that Alpaca can
  serve after a delisting (#104): it is not a trade and counts as missing;
- a symbol or row that resolves to no security;
- corporate-action categories this module does not store (mergers, stock
  dividends, ...): splits, cash dividends and spin-offs are
  `CorporateAction`s; name changes are `SymbolChange`s.

A malformed payload raises `ValueError`, never a partial record: a
missing field, a non-numeric, boolean, non-finite or non-positive rate, a
repeated key, or a placeholder whose zeros are not integers.
"""

from __future__ import annotations

import bisect
import functools
import itertools
import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from exchange_calendars.errors import DateOutOfBounds

from tradepartner.adapters.prices import (
    ActionType,
    Bar,
    CorporateAction,
    Merger,
    PriceSource,
    SymbolChange,
    UnknownSecurityIdError,
    action_first_seen_known_at,
    announcement_date_known_at,
    bar_known_at,
    check_request,
)
from tradepartner.calendar import all_sessions, is_session, next_session, previous_session
from tradepartner.config import AlpacaConfig, Settings, get_settings
from tradepartner.store import spinoff_splits as spinoff_split_list
from tradepartner.store.classify import EQUITY, listing_kind
from tradepartner.store.delistings import DELISTED
from tradepartner.store.dividend_reviews import DUPLICATE, ReviewedGroup, reviewed_groups
from tradepartner.store.master import _norm_title
from tradepartner.store.reviewed_spinoffs import ReviewedSpinoff, reviewed_spinoffs
from tradepartner.store.spinoff_splits import SpinoffSplit
from tradepartner.timeutil import ensure_tz_aware_utc
from tradepartner.universe import SHARES_FACT

_NEW_YORK = ZoneInfo("America/New_York")
_FEEDS = frozenset({"sip", "iex"})
_ACTIONS_SOURCE = "alpaca"
_SPLIT_CATEGORIES = frozenset({"forward_splits", "reverse_splits"})
_DIVIDEND_CATEGORIES = frozenset({"cash_dividends"})
#: The `source` of every bar and action this module returns (#819: the
#: rows a resolution repair may judge).
BAR_SOURCES = frozenset(f"alpaca_{feed}" for feed in _FEEDS)
ACTIONS_SOURCE = _ACTIONS_SOURCE
#: The suffix Alpaca puts on a when-issued symbol (#2112): a new spin-off
#: child is named `MSGR.WI` in `spin_offs.new_symbol` (and can be held under
#: it at the broker) before it trades regular-way as `MSGR`, the ticker the
#: master lists. `execution.reconcile_run` reads the same suffix.
WHEN_ISSUED_SUFFIX = ".WI"


def _packaged_reviewed_spinoffs() -> tuple[ReviewedSpinoff, ...]:
    return reviewed_spinoffs()


def regular_way_symbol(symbol: str) -> str:
    """`symbol` without a trailing `WHEN_ISSUED_SUFFIX` (`MSGR.WI` -> `MSGR`),
    else `symbol` as given (#2112). A bare `.WI` has no root and is returned
    as given."""
    if symbol.endswith(WHEN_ISSUED_SUFFIX) and len(symbol) > len(WHEN_ISSUED_SUFFIX):
        return symbol[: -len(WHEN_ISSUED_SUFFIX)]
    return symbol


Resolve = Callable[[str, date], str | None]


def _fail_closed[**P, R](parse: Callable[P, R]) -> Callable[P, R]:
    """Re-raise a malformed payload's `KeyError`, `IndexError`, `TypeError`,
    `AttributeError` or `ArithmeticError` as `ValueError` naming the parser."""

    @functools.wraps(parse)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return parse(*args, **kwargs)
        except (KeyError, IndexError, TypeError, AttributeError, ArithmeticError) as error:
            raise ValueError(f"{parse.__name__}: malformed payload: {error!r}") from error

    return wrapper


#: The US-equity symbols sent to Alpaca: letters only, with at most one
#: `.`-separated suffix (`BRK.B`). A ticker with a digit is a note or other
#: non-equity line (Citi's `C27C`, P&G's `PG25`); Alpaca rejected all 510
#: such tickers seen from 2019-08, one by one, and had bars for none (#792).
_ALPACA_SYMBOL = re.compile(r"[A-Z]+(\.[A-Z]+)?")
#: A one-letter share-class suffix written with `-` or `/` (`CRD-A`, `BRK/B`).
_CLASS_SUFFIX = re.compile(r"([A-Z]+)[-/]([A-Z])")
#: A filer's footnote marker or bracketed exchange after the symbol (#844):
#: trailing asterisks (`VAL*`), or one trailing bracketed footnote number
#: of one or two digits (`UPH(1)`, `LCINQ (1)`; never a year) or exchange
#: name (`BAX (NYSE)`), with the spaces before it. Any other bracketed
#: group (`HEI (A)`, `GOOG (Class C)`, `BAC (Series L)`) names a class or
#: series and is left alone, so it stays no symbol rather than another
#: class's.
_FOOTNOTE = re.compile(
    r"(.*?[^\s*(])\s*(?:\*+|\(\s*(?:\d{1,2}|NYSE(?:\s+(?:AMERICAN|MKT|ARCA))?|NASDAQ(?:\s*[GC][SM])?"
    r"|AMEX|CBOE|BATS)\s*\))",
    re.IGNORECASE,
)


def _strip_footnote(ticker: str) -> str:
    """`ticker` less one trailing footnote marker (`_FOOTNOTE`), trimmed of
    spaces and quotes at both ends; a field that is only a marker stays."""
    trimmed = ticker.strip().strip("\"'").strip()
    match = _FOOTNOTE.fullmatch(trimmed)
    return match[1] if match else trimmed


def alpaca_symbol(ticker: str) -> str | None:
    """`ticker` in Alpaca's symbol form, or `None` when it has none.

    Spaces and quotes at both ends are trimmed, one trailing footnote
    marker or bracketed exchange dropped (`VAL*`, `BAX (NYSE)`: #844),
    letters upper-cased and a one-letter class suffix after `-` or `/`
    written with `.`; a non-ASCII ticker, or whatever then falls outside
    `_ALPACA_SYMBOL`, is `None`, never a guessed symbol."""
    trimmed = _strip_footnote(ticker)
    if not trimmed.isascii():  # upper() folds some letters into ASCII ('\ufb01' -> 'FI')
        return None
    norm = trimmed.upper()
    if match := _CLASS_SUFFIX.fullmatch(norm):
        norm = f"{match[1]}.{match[2]}"
    return norm if _ALPACA_SYMBOL.fullmatch(norm) else None


#: The exchange whose cover pages write a class ticker without the dot (#1219).
CLASS_SYMBOL_EXCHANGE = "NYSE"


def master_symbol(row: Mapping[str, Any], class_symbols: Mapping[str, str] | None) -> str | None:
    """A listing row's ticker in Alpaca's form: `alpaca_symbol`, except that
    a NYSE row whose folded ticker is a key of `class_symbols`
    (`alpaca.class_symbols`, #1219: `BFB` -> `BF.B`) takes the named symbol.
    Nothing is derived from the spelling: Nasdaq writes class shares
    undotted as the real symbol (`SENEB`), and so do `CVNA` and `WLYB`."""
    folded = alpaca_symbol(str(row["ticker"]))
    if folded is not None and class_symbols and row.get("exchange") == CLASS_SYMBOL_EXCHANGE:
        return class_symbols.get(folded, folded)
    return folded


# --- resolution ----------------------------------------------------------


@dataclass(frozen=True)
class TickerSpan:
    """One security trading under one ticker from `start` until `end`
    (exclusive; `None` while no later listing of the security ends it).
    `filing_name` is true when every one of the span's listing rows was read
    from a filing's own file names (#1597), so the span is new evidence the
    backfill's collision and dispute counts judge; a survivor whose span
    also has a `snapshot_static` row keeps one span and is not."""

    security_id: str
    ticker: str
    start: date
    end: date | None
    filing_name: bool = False

    def covers(self, session: date) -> bool:
        return self.start <= session and (self.end is None or session < self.end)


#: Ticker fields that name no ticker, compared upper-cased after trimming
#: spaces, quotes and brackets at both ends; a field with no letter is one
#: too ('-', '0'). `NA` is on the list although Nano Labs trades as `NA`:
#: filers also write it for "not applicable", and a later such row would
#: take Nano Labs' bars (#736 review), so `NA` is left out and counted.
PLACEHOLDER_TICKERS = frozenset({"", "N/A", "NA", "NONE", "NOT APPLICABLE", "TRADING SYMBOL"})
#: Words that are placeholders unless written in capitals: XBRL booleans
#: and filers' words come in lower or mixed case ('true', 'No'), while a
#: real symbol is upper-case (TrueCar's `TRUE`).
PLACEHOLDER_WORDS = frozenset({"TRUE", "FALSE", "YES", "NO"})


def is_placeholder_ticker(ticker: str) -> bool:
    """True for a ticker field that names no ticker (`PLACEHOLDER_TICKERS`,
    `PLACEHOLDER_WORDS` not in capitals, or no letter at all)."""
    trimmed = ticker.strip().strip("\"'()").strip()
    norm = trimmed.upper()
    if norm in PLACEHOLDER_WORDS:
        return trimmed != norm
    return norm in PLACEHOLDER_TICKERS or not any("A" <= c <= "Z" for c in norm)


@dataclass(frozen=True)
class ResolverReport:
    """What `ListingResolver` leaves unassigned, for the run row: listing
    rows under a placeholder ticker, of a non-equity class (by kind, see
    `store.classify.listing_kind`), of a security listing two tickers on
    one day (from that day), and spans that are later-class (another class
    of the company already held the ticker), co-registrant or disputed (a
    claim on a live holder's ticker, #793), ambiguous (another security's
    span of the ticker starts the same day) or contested; and (#819) the
    spans ended at their own delisting, those kept through a delisting by a
    later row of their ticker, and the same-day typo rows dropped; (#844)
    the equity rows whose ticker is no symbol that were ignored; (#847) the
    spans ended at a stopped line; and (#943) the spans of an owner-accepted
    relisting kept through one; (#974) the securities given a first-span
    lead and those refused one for a reused ticker; and (#1314, rule 8)
    the spans ended where another issuer took the ticker and the first-span
    leads clipped to such a hand-over; (#1597) the sessions another
    security lost to a `filing_name` span; and (#1696) the stored symbol
    changes followed, those refused and those matching no listing
    (`_follow_changes`), and (#3471) the refused ones that still end their
    old ticker because a sibling class lists the new one; (#4120) the rename
    rows read as their change because a sibling class lists the ticker later
    (`_drop_sibling_renames`); (#4102) the claims share counts settled for
    the holder (a subsidiary's) or the claimant (a successor's), the
    same-day spans dropped for another security's count, and the tickers of
    the live disputed, ambiguous and contested spans that leave a ticker to
    no one on the run's day (`unassigned`)."""

    placeholder: int = 0
    non_equity: Mapping[str, int] = field(default_factory=dict)
    same_day_securities: int = 0
    same_day_listings: int = 0
    later_class_spans: int = 0
    ambiguous_spans: int = 0
    contested_spans: int = 0
    co_registrant_spans: int = 0
    disputed_spans: int = 0
    ended_spans: int = 0
    same_day_typos: int = 0
    kept_spans: int = 0
    successor_duplicates: int = 0
    unreadable: int = 0
    stopped_spans: int = 0
    accepted_relistings: int = 0
    first_span_leads: int = 0
    first_span_refused: int = 0
    handover_spans: int = 0
    first_span_clipped: int = 0
    filename_disputes: int = 0
    symbol_changes_followed: int = 0
    symbol_changes_unmatched: int = 0
    symbol_changes_refused: int = 0
    symbol_changes_ended: int = 0
    chain_early_starts: int = 0
    successor_cut_spans: int = 0
    sibling_renames_dropped: int = 0
    subsidiary_spans: int = 0
    successor_spans: int = 0
    tie_spans: int = 0
    unassigned: tuple[str, ...] = ()
    return_leads: int = 0

    def summary(self) -> str:
        """One line for an `ingestion_runs` message."""
        kinds = ", ".join(f"{n} {kind}" for kind, n in sorted(self.non_equity.items()))
        return (
            f"resolver left out {self.placeholder} placeholder-ticker and "
            f"{sum(self.non_equity.values())} non-equity listings ({kinds or 'none'}), "
            f"{self.same_day_listings} listings of {self.same_day_securities} securities "
            f"listing two tickers on one day; {self.later_class_spans} later-class, "
            f"{self.ambiguous_spans} ambiguous and "
            f"{self.contested_spans} contested spans unassigned; "
            f"{self.co_registrant_spans} co-registrant and {self.disputed_spans} disputed "
            f"claims on another company's ticker; {self.ended_spans} spans ended at their "
            f"own delisting, {self.kept_spans} kept through one by a later row of the "
            f"ticker; {self.same_day_typos} same-day typo listings dropped; "
            f"{self.successor_duplicates} predecessor rows duplicated by a successor; "
            f"{self.unreadable} unreadable-ticker listings ignored; "
            f"{self.stopped_spans} spans ended at a stopped line despite a later row, "
            f"{self.accepted_relistings} kept through a stopped line by "
            "alpaca.accepted_relistings; "
            f"{self.first_span_leads} securities led by a first-span lead, "
            f"{self.first_span_refused} refused one for a reused ticker, "
            f"{self.first_span_clipped} clipped to a hand-over; "
            f"{self.handover_spans} spans ended where another issuer took the ticker; "
            f"{self.filename_disputes} sessions another security lost to a filing_name span; "
            f"{self.symbol_changes_followed} symbol changes followed, "
            f"{self.symbol_changes_refused} refused (the new ticker not theirs on the day), "
            f"{self.symbol_changes_ended} of them ending the old ticker (a sibling class "
            "lists the new one), "
            f"{self.symbol_changes_unmatched} matching no listing; "
            f"{self.chain_early_starts} chained spans started early (rule 9); "
            f"{self.successor_cut_spans} old-id spans ended at a repair successor's start; "
            f"{self.sibling_renames_dropped} rename rows read as their change (a sibling "
            "class lists the ticker later); "
            f"{self.subsidiary_spans} subsidiary and {self.successor_spans} successor claims "
            f"settled by share counts, {self.tie_spans} same-day spans by one; "
            f"{self.return_leads} old symbols leading back to their registrant after a change; "
            f"live spans no one holds: {_named(self.unassigned)}"
        )


#: How many tickers `ResolverReport.summary` names before it counts the rest.
_NAMED_MAX = 20


def _named(tickers: Sequence[str]) -> str:
    """`tickers` comma-joined, the first `_NAMED_MAX` named and the rest
    counted; `none` for none (#4102: a live name can't sit unnoticed)."""
    if not tickers:
        return "none"
    shown = ", ".join(tickers[:_NAMED_MAX])
    rest = len(tickers) - _NAMED_MAX
    return shown if rest <= 0 else f"{shown} and {rest} more"


@dataclass(frozen=True)
class RegistrantEvidence:
    """What the store says, at one run, about whether a ticker's holder
    still trades under it (#793): per company (the CIK of `<cik>` and
    `<cik>:<class>` ids), the day it last filed a cover-page share count
    and every `(as_of_date, value)` share count it reported; per security,
    the effective days of its delisted (not transferred) equity listings,
    and each such listing as `(valid_from, ticker, effective day)` (#819:
    which span it ends; the ticker as `ListingResolver` keys it); the run's
    day, and how many days without a share count make a company quiet.
    (#847) Each such listing's last bar before its security's next row,
    keyed `(security_id, valid_from, ticker)`, and how many sessions
    without a bar before that next row mean the line had stopped trading
    (`master.transfer_window_sessions`; `None`: never judged). (#3056)
    Each such listing's Form 25 filing day (New York), keyed like
    `last_bars`, and per `(security_id, filing day)` the security's last
    traded bar on or before that day (`filed_bars`, from bars known at the
    run): a line with no bar for more than the window before its Form 25
    was filed had stopped trading there, and its span ends the session
    after that bar instead of on the effective day."""

    last_filed: Mapping[str, date]
    share_counts: Mapping[str, frozenset[tuple[date, float]]]
    delisted_on: Mapping[str, tuple[date, ...]]
    as_of: date
    quiet_after_days: int
    delisted_listings: Mapping[str, tuple[tuple[date, str, date], ...]] = field(
        default_factory=dict
    )
    last_bars: Mapping[tuple[str, date, str], date] = field(default_factory=dict)
    stop_after_sessions: int | None = None
    filed_on: Mapping[tuple[str, date, str], date] = field(default_factory=dict)
    filed_bars: Mapping[tuple[str, date], date] = field(default_factory=dict)
    filed_days: Mapping[str, tuple[date, ...]] = field(default_factory=dict)
    #: #4103: the Alpaca symbols active and tradable, on an exchange of
    #: `universe.exchanges`, in the assets snapshot known at the run
    #: (`universe.alpaca_listed_symbols`); empty before the first snapshot.
    listed_symbols: frozenset[str] = frozenset()
    #: #4103: the Alpaca symbols of every asset in that snapshot, whatever its
    #: status or exchange (`universe.alpaca_asset_symbols`).
    asset_symbols: frozenset[str] = frozenset()

    def files_since(self, security_id: str, day: date) -> bool:
        """#4103: True when `security_id`'s company filed a share count after
        `day`, known by the run's day, and is not quiet at the run (its last
        such filing no more than `quiet_after_days` before `as_of`): the
        registrant went on after `day`."""
        days = [d for d in self.filed_days.get(_company(security_id), ()) if d <= self.as_of]
        if not days:
            return False
        last = max(days)
        return last > day and (self.as_of - last).days <= self.quiet_after_days

    own_counts: Mapping[str, tuple[tuple[date, float, date], ...]] = field(default_factory=dict)
    successor_count_tolerance: float = 0.05

    def _counts(self, security_id: str) -> dict[date, float]:
        """#4102: the share counts reported for `security_id` itself (not its
        company's other ids), per `as_of_date` the largest, from filings
        known on or before the run's day (no later filing settles a claim)."""
        counts: dict[date, float] = {}
        for day, value, known in self.own_counts.get(security_id, ()):
            if known <= self.as_of:
                counts[day] = max(value, counts.get(day, value))
        return counts

    def settle(self, holder: str, claimant: str, start: date) -> str | None:
        """#4102: which of a live `holder` and a `claimant` listing its
        ticker from `start` (no shared count, rule 6) the share counts each
        security reported for itself show trading under it: `holder` (the
        claimant is a subsidiary or a late cover page), `claimant` (a
        holding-company successor, or a reuse while the holder's rows lag), or
        `None` (still disputed).

        The claimant's count is its latest for a date no more than
        `quiet_after_days` before `start`. With none, the holder keeps the
        ticker when its latest count for `start` or later lies within
        `successor_count_tolerance` of its latest count before `start` (the
        same float still trades under it), else `None`: a predecessor that
        goes on filing as a 100-share subsidiary of its successor does not
        keep the ticker.
        A holder that never reported a count of its own (a tracking class
        whose company reports under other ids) yields to the claimant.
        Against the claimant stands the holder's latest count: the claimant
        holds only when the holder reported nothing for the earlier of
        `start` and the claimant's date or later (it stopped) and the two
        counts lie within `successor_count_tolerance` (the float exchanged
        one for one). The holder keeps it when both reported a count for one
        date no more than `quiet_after_days` before `start` (one combined cover
        page: Spire and Laclede Gas for 2023-01-27) and the holder's is the
        larger (a subsidiary reports the few shares its parent holds); any
        other case stays disputed (GS Acquisition II's GSAH beside Vertiv's
        lagging rows). A subsidiary filing before its parent's
        next count therefore never takes the ticker for a while."""
        mine = self._counts(claimant)
        fresh = [day for day in mine if day >= start - timedelta(days=self.quiet_after_days)]
        theirs = self._counts(holder)
        if not fresh:
            return holder if self._kept_count(theirs, start) else None
        if not theirs:
            return claimant
        day = max(fresh)
        last = max(theirs)
        held, value = theirs[last], mine[day]
        stopped = last < min(start, day)
        if stopped and abs(value - held) <= self.successor_count_tolerance * held:
            return claimant
        since = start - timedelta(days=self.quiet_after_days)
        shared = [both for both in fresh if both in theirs and both >= since]
        if shared and theirs[max(shared)] > mine[max(shared)]:
            return holder  # one cover page reported both: the parent's is the listed stock
        return None

    def _kept_count(self, counts: Mapping[date, float], start: date) -> bool:
        """#4102: whether `counts` hold a count for `start` or later within
        `successor_count_tolerance` of the latest count before `start`."""
        after = [day for day in counts if day >= start]
        before = [day for day in counts if day < start]
        if not after:
            return False
        if not before:
            return True  # no earlier float to have collapsed (a new registrant)
        prior = counts[max(before)]
        return abs(counts[max(after)] - prior) <= self.successor_count_tolerance * prior

    def tie_winner(self, one: str, other: str, start: date) -> str | None:
        """#4102: of two securities whose spans of one ticker start on
        `start`, the one that alone reported a share count for itself for
        `start` or later (Atlanta Braves Holdings' Series C beside Liberty
        Media's late cover page for `BATRK`); `None` when both or neither
        did."""
        reporting = [sid for sid in (one, other) if any(day >= start for day in self._counts(sid))]
        return reporting[0] if len(reporting) == 1 else None

    def stopped_at(self, security_id: str, valid_from: date, ticker: str) -> date | None:
        """The session after the last bar of the delisted listing
        `(security_id, valid_from, ticker)` when its line had stopped
        trading before its Form 25 was filed (#3056): more than
        `stop_after_sessions` sessions lie strictly between that bar and the
        session after the filing day (the filing day counted when a session),
        so no bar sat within the window before the filing. Post-bankruptcy
        equity first printing under the old ticker before the old Form 25
        takes effect (WW, 2025-07-07, effective 07-13; the old line's last
        print 05-15) is then no one's (rule 7). `None` without a filing
        day, a bar or a window, or when the line traded within the window."""
        filed = self.filed_on.get((security_id, valid_from, ticker))
        if filed is None or self.stop_after_sessions is None:
            return None
        last_bar = self.filed_bars.get((security_id, filed))
        if last_bar is None or last_bar < valid_from:
            return None
        window = self.stop_after_sessions
        if _sessions_between(last_bar, next_session(filed), window + 1) <= window:
            return None
        return next_session(last_bar)

    def stopped_before(
        self, security_id: str, valid_from: date, ticker: str, row: date, effective: date
    ) -> bool:
        """True when the delisted listing `(security_id, valid_from, ticker)`,
        whose delisting takes effect on `effective`, had stopped trading
        before a later row of its span on `row` (#847): its last bar is
        before `effective` and more than `stop_after_sessions` sessions lie
        strictly between that bar and `row`. False without a last bar or a
        window, and (#943) when the last bar is on or after `effective`:
        the line went on trading through that delisting (Seagate's 2010
        redomicile), so a later gap in the stored bars is a hole, not a stop."""
        last_bar = self.last_bars.get((security_id, valid_from, ticker))
        if last_bar is None or self.stop_after_sessions is None or last_bar >= effective:
            return False
        return _sessions_between(last_bar, row, self.stop_after_sessions + 1) > (
            self.stop_after_sessions
        )

    def left_on(self, security_id: str, since: date) -> date | None:
        """The first day `security_id` no longer trades, as far as the
        evidence shows: the earliest effective day on or after `since` of a
        delisted equity listing, or the day after its company's last share
        count once that is more than `quiet_after_days` before `as_of`;
        `None` while neither applies."""
        days = [day for day in self.delisted_on.get(security_id, ()) if day >= since]
        last = self.last_filed.get(_company(security_id))
        if last is not None and (self.as_of - last).days > self.quiet_after_days:
            days.append(last + timedelta(days=1))
        return min(days, default=None)

    def knows(self, security_id: str) -> bool:
        """True when the evidence has a share count or a delisting for it."""
        return _company(security_id) in self.last_filed or security_id in self.delisted_on

    def same_count(self, one: str, other: str, around: date) -> bool:
        """True when the two companies reported one share count for one
        date no more than `quiet_after_days` before `around` or later (the
        combined filing behind a claimant's listing, not a coincidence)."""
        empty: frozenset[tuple[date, float]] = frozenset()
        mine = self.share_counts.get(_company(one), empty)
        shared = mine & self.share_counts.get(_company(other), empty)
        since = around - timedelta(days=self.quiet_after_days)
        return any(day >= since for day, _ in shared)


def registrant_evidence(
    facts: Iterable[Mapping[str, Any]],
    listing_ends: Iterable[Mapping[str, Any]],
    *,
    as_of: date,
    quiet_after_days: int,
    transfer_window_sessions: int,
    class_symbols: Mapping[str, str] | None = None,
    filed_bars: Mapping[tuple[str, date], date] | None = None,
    successor_count_tolerance: float = 0.05,
    listed_symbols: Collection[str] = (),
    asset_symbols: Collection[str] = (),
) -> RegistrantEvidence:
    """`RegistrantEvidence` from `facts` rows (`shares_outstanding` only;
    the UTC day of `known_at` is the filing day) and `listing_ends` rows
    (`store.delistings.listing_ends_as_of`: only `status == "delisted"` of
    an equity listing by `store.classify.listing_kind`, on its
    `effective_on`, else the day after its `end_session`, never before the
    day after the Form 25's acceptance (`delisting_filed_at`, when given),
    with the listing's `valid_from` and ticker; a transfer is not
    leaving), with each such listing's `end_session` as its last bar and
    `transfer_window_sessions` as the stop window (#847); `filed_bars`
    (#3056, `repair.filed_bars`) maps `(security_id, Form 25 New York
    filing day)` to the security's last traded bar on or before it."""
    last: dict[str, date] = {}
    counts: dict[str, set[tuple[date, float]]] = defaultdict(set)
    own: dict[str, set[tuple[date, float, date]]] = defaultdict(set)
    filed_days: dict[str, set[date]] = defaultdict(set)
    for row in facts:
        if row["fact_name"] != SHARES_FACT:
            continue
        company = _company(str(row["security_id"]))
        filed = ensure_tz_aware_utc(row["known_at"], field_name="known_at").date()
        last[company] = max(last.get(company, filed), filed)
        counts[company].add((row["as_of_date"], float(row["value"])))
        own[str(row["security_id"])].add((row["as_of_date"], float(row["value"]), filed))
        filed_days[company].add(filed)
    delisted: dict[str, set[date]] = defaultdict(set)
    ended: dict[str, set[tuple[date, str, date]]] = defaultdict(set)
    last_bars: dict[tuple[str, date, str], date] = {}
    filed_on: dict[tuple[str, date, str], date] = {}
    for row in listing_ends:
        if (
            row["status"] != DELISTED
            or listing_kind(str(row["ticker"]), row["class_title"]) != EQUITY
        ):
            continue
        day = row["effective_on"] or (
            row["end_session"] + timedelta(days=1) if row["end_session"] else None
        )
        accepted = row.get("delisting_filed_at")
        if day is not None and accepted is not None:  # never before the Form 25 is known
            known = ensure_tz_aware_utc(accepted, field_name="delisting_filed_at").date()
            day = max(day, known + timedelta(days=1))
        if day is not None:
            ticker = str(row["ticker"])
            delisted[str(row["security_id"])].add(day)
            keyed = master_symbol(row, class_symbols) or ticker
            ended[str(row["security_id"])].add((row["valid_from"], keyed, day))
            if row["end_session"] is not None:
                last_bars[(str(row["security_id"]), row["valid_from"], keyed)] = row["end_session"]
            if accepted is not None:
                filed_at = ensure_tz_aware_utc(accepted, field_name="delisting_filed_at")
                filed_on[(str(row["security_id"]), row["valid_from"], keyed)] = filed_at.astimezone(
                    _NEW_YORK
                ).date()
    return RegistrantEvidence(
        last_filed=last,
        share_counts={company: frozenset(rows) for company, rows in counts.items()},
        delisted_on={sid: tuple(sorted(days)) for sid, days in delisted.items()},
        as_of=as_of,
        quiet_after_days=quiet_after_days,
        delisted_listings={sid: tuple(sorted(rows)) for sid, rows in ended.items()},
        last_bars=last_bars,
        stop_after_sessions=transfer_window_sessions,
        filed_on=filed_on,
        filed_bars=dict(filed_bars or {}),
        own_counts={sid: tuple(sorted(rows)) for sid, rows in own.items()},
        successor_count_tolerance=successor_count_tolerance,
        filed_days={company: tuple(sorted(days)) for company, days in filed_days.items()},
        listed_symbols=frozenset(listed_symbols),
        asset_symbols=frozenset(asset_symbols),
    )


def _sessions_between(first: date, last: date, cap: int) -> int:
    """XNYS sessions strictly between `first` and `last`, counted up to
    `cap` (enough to tell a gap above a window)."""
    count, day = 0, next_session(first)
    while day < last and count < cap:
        count, day = count + 1, next_session(day)
    return count


def _sessions_in(first: date, last: date) -> int:
    """XNYS sessions in `[first, last)`, none when the range is empty
    (#1597: the disputed sessions of one resolution change)."""
    count, day = 0, first if is_session(first) else next_session(first)
    while day < last:
        count, day = count + 1, next_session(day)
    return count


def _sessions_through(first: date, last: date) -> Sequence[date]:
    """XNYS sessions in `[first, last]`, ascending: one slice of the cached
    `all_sessions()` (#3234: `ListingResolver._takes` walked each day with
    `next_session`, ~1M calendar calls per store resolver). A range not
    inside the calendar walks day by day as before, so a date off the
    calendar raises as it did."""
    sessions = all_sessions()
    if not sessions or first < sessions[0] or first > sessions[-1] or last >= sessions[-1]:
        out: list[date] = []
        day = first if is_session(first) else next_session(first)
        while day <= last:
            out.append(day)
            day = next_session(day)
        return out
    return sessions[bisect.bisect_left(sessions, first) : bisect.bisect_right(sessions, last)]


def _sessions_after(end: date, session: date, cap: int) -> int:
    """XNYS sessions after `end` through `session`, the bar's own session
    counted and `end` itself not, counted up to `cap` (enough to tell a gap
    above a window): #1597's collision gap, the mirror of
    `_sessions_between` with the bar counted: the result reaches `cap` when
    the bar is `cap` or more sessions after `end`, so called with
    `cap = window + 1` the first collision is the bar `window + 1`
    sessions after it."""
    count, day = 0, next_session(end)
    while day <= session and count < cap:
        count, day = count + 1, next_session(day)
    return count


def _traded_sessions(rows: Iterable[Mapping[str, Any]]) -> Iterator[date]:
    """The sessions of a payload symbol's traded rows (#1597): every row but
    the zero-volume placeholder bar (`v == 0` and `n == 0`) Alpaca pads a
    delisted symbol with (#104), which is no trade."""
    for row in rows:
        if not (_is_int_zero(row.get("v")) and _is_int_zero(row.get("n"))):
            yield _session_of(row["t"])


@dataclass(frozen=True)
class RenameLead:
    """A rename's lead window (#843): `security_id` traded as `old` and
    then as `new` from `end` (its listing's `valid_from`); on sessions in
    `[start, end)`, rows under `new` may be its own (see `lead`)."""

    security_id: str
    old: str
    new: str
    start: date
    end: date


@dataclass(frozen=True)
class FirstSpanLead:
    """A first span's lead window (#974): `security_id`'s first span holds
    `ticker` from `end` (its start); on sessions in `[start, end)`, from the
    security's first session, rows under `ticker` may be its own (see
    `ListingResolver.lead`)."""

    security_id: str
    ticker: str
    start: date
    end: date


@dataclass(frozen=True)
class ReturnLead:
    """A return lead (#4103): `security_id`'s span under `ticker` was ended
    on `start` by a stored change into a symbol it never filed under (a
    bankruptcy `Q` symbol); from `start` on, rows under `ticker` may be its
    own again (see `ListingResolver.lead`)."""

    security_id: str
    ticker: str
    start: date


@dataclass(frozen=True)
class Handover:
    """A rule-8 window (#1314): `security_id` held `ticker` until its last
    bar; from `start` (the session after it, H) to `end` (the first span of
    the ticker of another company, D) the ticker resolves to it no more.
    `span` is its span as cut."""

    security_id: str
    ticker: str
    start: date
    end: date
    span: TickerSpan


@dataclass(frozen=True)
class ChainWindow:
    """A rule-9 window (#821, T187b): a chained successor `security_id` traded
    under `ticker` from `start` (its predecessor's span end) to `end` (its own
    first listing row), where rule 9 starts its first span of the ticker."""

    security_id: str
    ticker: str
    start: date
    end: date


#: `(security_id, start, before)` -> the session of the security's last
#: traded Alpaca bar in `[start, before)` known at the run, or `None`
#: (rule 8, #1314; `repair.store_resolver` reads it from `prices_daily`).
LastBar = Callable[[str, date, date], date | None]


@dataclass(frozen=True)
class _Row:
    day: date
    ticker: str
    kind: str  # EQUITY or the non-equity kind; "placeholder" for no ticker
    written: str | None = None  # an unreadable ticker read as `ticker` (#844)
    filing_name: bool = False  # read from a filing's own file names (#1597)
    known_at: datetime | None = None  # when the row's filing was known (#3291)


_PLACEHOLDER = "placeholder"
_CO_REGISTRANT = "co-registrant"
_DISPUTED = "disputed"
#: #4102: a claim the share counts settle for the holder (the claimant is a
#: subsidiary or a late cover page) or for the claimant (a successor).
_SUBSIDIARY = "subsidiary"
_SUCCESSOR = "successor"
#: The `provenance` of a listing row read from a filing's own file names
#: (#1597, `store.schema`), the rows whose spans only the backfill's
#: collision and dispute counts judge.
_FILING_NAME = "filing_name"
#: A listing row taken from today's snapshot and dated back (`store.master`).
_SNAPSHOT_STATIC = "snapshot_static"
#: The `provenance` of a rename row `store.master.derive_rename_listings`
#: writes (#3057), among other companies-snapshot rows.
_SNAPSHOT = "snapshot"


class ListingResolver:
    """`(ticker, session) -> security_id` from master `listings` rows; see
    the module docstring for the rules. A row's `class_title` is optional
    (an untitled row is judged by its ticker suffix). `accepted_relistings`
    (`alpaca.accepted_relistings`, #943) are security ids whose spans rule
    7's stopped-line cut (#847) never ends. `first_sessions` (#974) maps a
    security id to its first session and turns on the first-span lead;
    `None` leaves every mapping as without it. `symbol_changes` (#1696) are
    `symbol_changes` rows (`security_id`, `old_symbol`, `new_symbol`,
    `process_date`) known at the run, followed where the listings lag them
    (the module docstring's **Symbol changes**)."""

    report: ResolverReport

    def __init__(
        self,
        listings: Iterable[Mapping[str, Any]],
        evidence: RegistrantEvidence | None = None,
        *,
        rename_lead_days: int = 0,
        accepted_relistings: Collection[str] = (),
        first_sessions: Mapping[str, date] | None = None,
        class_symbols: Mapping[str, str] | None = None,
        last_bar: LastBar | None = None,
        handover_sessions: int | None = None,
        symbol_changes: Iterable[Mapping[str, Any]] = (),
        chains: Iterable[tuple[str, str]] = (),
    ) -> None:
        # `listings` is read twice more below (#1597: the `filing_name`
        # count's guard and the merge-base resolver), and the store passes a
        # generator (`repair.store_resolver`), so it is materialised once
        # here rather than exhausted on the first pass. So are the changes,
        # read again by the merge base and by a rebuild after a refusal.
        listings = list(listings)
        # Rule 9 (#821, T187b): the chained predecessors whose successors
        # continue them. The pairs are read once; `accepted_relistings` names
        # a predecessor re-keyed to its successor, so its stopped-line
        # exemption follows the chain.
        self._chains: tuple[tuple[str, str], ...] = tuple(
            (str(predecessor), str(successor)) for predecessor, successor in chains
        )
        chain_map = {predecessor: successor for predecessor, successor in self._chains}
        accepted_relistings = [chain_map.get(str(sid), str(sid)) for sid in accepted_relistings]
        changes = [
            (
                str(change["security_id"]),
                change["process_date"],
                str(change["old_symbol"]),
                str(change["new_symbol"]),
            )
            for change in symbol_changes
        ]
        changes = _carry_orphan_changes(listings, changes, class_symbols)
        # #4120: a rename row on an id whose sibling class lists the new
        # ticker later is read as the change itself (#3471 then ends it at
        # the sibling's first row), never as a span that makes the
        # sibling's own cover pages later-class.
        listings, sibling_renames = _drop_sibling_renames(listings, changes, class_symbols)
        alias_changes = list(changes)
        options: dict[str, Any] = {
            "rename_lead_days": rename_lead_days,
            "accepted_relistings": accepted_relistings,
            "first_sessions": first_sessions,
            "class_symbols": class_symbols,
            "last_bar": last_bar,
            "handover_sessions": handover_sessions,
        }
        # A followed change is refused, and the resolver built again without
        # it, when the rules then give its new ticker to no one or to another
        # security on its day (another company still holds it by a lagging
        # row, a tie, a contest), or when it takes a session of its old or
        # new ticker from another security that held it without the changes
        # (a sibling class already listing the new ticker, #1696 review): a
        # change only ever adds sessions to its own security.
        refused = 0
        # #3471: a change refused because another id of its issuer lists the
        # new ticker (a sibling class, `_sibling_start`) still ends its old
        # ticker on its security at the process date: Alpaca serves the old
        # symbol no bar of it after the change, and a later reuser of the
        # symbol must not price it (GLBL -> ALTI while AlTi's Class A id lists
        # ALTI, then another issuer's GLBL from 2024-09-17). Up to the
        # sibling's first row under the new ticker the security trades under
        # it (FVAC -> MP of 2020-11-18, MP's class id listed from 2021-03-22).
        ends: set[tuple[str, date, str, str, date | None]] = set()
        base: ListingResolver | None = None
        while True:
            late, followed = self._build(listings, evidence, changes, ends=ends, **options)
            if not late and followed:
                if base is None:
                    base = ListingResolver(listings, evidence, **options)
                late = {change for change in followed if self._takes(base, change)}
            if not late:
                # A window that takes a session of its new ticker from another
                # security the listings alone give it to is dropped, as a
                # followed change taking one is refused (#1696); the end stays.
                windowed = [end for end in ends if end[4] is not None]
                if windowed and base is None:
                    base = ListingResolver(listings, evidence, **options)
                taking = {end for end in windowed if base is not None and _window_takes(base, end)}
                if not taking:
                    break
                ends = (ends - taking) | {(*end[:4], None) for end in taking}
                continue
            changes = [change for change in changes if change not in late]
            refused += len(late)
            for security_id, day, old, new in late:
                sibling = _sibling_start(listings, security_id, new, class_symbols)
                if sibling is not None:
                    ends.add((security_id, day, old, new, sibling if sibling > day else None))
        self._ends = frozenset(ends)  # #3471, for an audit of which changes ended
        if sibling_renames:
            self.report = replace(self.report, sibling_renames_dropped=sibling_renames)
        if refused:
            self.report = replace(
                self.report,
                symbol_changes_refused=refused,
                symbol_changes_ended=self._ends_applied,
            )
        # #4102: name every ticker a live disputed, ambiguous or contested
        # span leaves to no one on the run's day, so a live name never sits
        # without bars unnoticed.
        day = self.run_day
        live = {
            span.ticker
            for span in (*self._disputed, *self._ambiguous, *self._contested)
            if span.covers(day)
        }
        self.report = replace(
            self.report,
            unassigned=tuple(
                sorted(
                    ticker
                    for ticker in live
                    if self.resolve(ticker, day) is None and self.lead(ticker, day) is None
                )
            ),
        )
        # #3054: each security's listing rows (day, ticker, provenance), for
        # `backdated`, and its first session, the alias's lower bound.
        self._listing_rows: dict[str, list[tuple[date, str, str | None]]] = defaultdict(list)
        for row in listings:
            provenance = row.get("provenance")
            written = None if provenance is None else str(provenance)
            self._listing_rows[str(row["security_id"])].append(
                (row["valid_from"], str(row["ticker"]), written)
            )
        for listed_rows in self._listing_rows.values():
            listed_rows.sort(key=lambda item: item[0])
        self._alias_floor = dict(first_sessions) if first_sessions is not None else None
        # #3054: every stored change (refused ones too: the alias has its own
        # guards) as an action alias, per security in process-date order.
        self._alias_changes: dict[str, list[tuple[date, str, str]]] = defaultdict(list)
        self._alias_by_old: dict[str, set[str]] = defaultdict(set)
        for security_id, day, before, after in alias_changes:
            old_symbol, new_symbol = alpaca_symbol(before), alpaca_symbol(after)
            if old_symbol is None or new_symbol is None or old_symbol == new_symbol:
                continue  # an unsendable symbol, or a CUSIP-only change
            self._alias_changes[security_id].append((day, old_symbol, new_symbol))
            self._alias_by_old[old_symbol].add(security_id)
        for listed in self._alias_changes.values():
            listed.sort()

    def _build(
        self,
        listings: list[Mapping[str, Any]],
        evidence: RegistrantEvidence | None,
        changes: list[tuple[str, date, str, str]],
        *,
        ends: Collection[tuple[str, date, str, str, date | None]] = (),
        rename_lead_days: int,
        accepted_relistings: Collection[str],
        first_sessions: Mapping[str, date] | None,
        class_symbols: Mapping[str, str] | None,
        last_bar: LastBar | None,
        handover_sessions: int | None,
    ) -> tuple[set[tuple[str, date, str, str]], list[tuple[str, date, str, str]]]:
        """Build every mapping from `listings` with `changes` followed and
        each of `ends` `(security_id, process_date, old, new, until)` (#3471:
        a change refused for a sibling class) ending that security's equity
        span under `old` on the process date, and, with `until`, giving it a
        span under `new` from that day to the earlier of `until` (the
        sibling's first row under `new`) and the old span's end; the followed
        changes the built mapping does not honour (to refuse), and every
        change followed."""
        changes_of: dict[str, list[tuple[date, str, str]]] = defaultdict(list)
        for security_id, day, before, after in changes:
            changes_of[security_id].append((day, before, after))
        ends_of: dict[str, list[tuple[date, str, str, date | None]]] = defaultdict(list)
        for security_id, day, symbol, renamed, until in ends:
            ends_of[security_id].append((day, symbol, renamed, until))
        self._ends_applied = 0
        followed: list[tuple[str, date, str, str]] = []
        unmatched = 0
        self._evidence = evidence
        self._accepted = frozenset(accepted_relistings)
        by_security: dict[str, list[_Row]] = defaultdict(list)
        for row in listings:
            ticker = str(row["ticker"])
            kind = (
                _PLACEHOLDER
                if is_placeholder_ticker(ticker)
                else listing_kind(ticker, row.get("class_title"))
            )
            if kind != _PLACEHOLDER:  # one ticker per Alpaca symbol (#737)
                ticker = master_symbol(row, class_symbols) or ticker
            by_security[str(row["security_id"])].append(
                _Row(
                    row["valid_from"],
                    ticker,
                    kind,
                    filing_name=row.get("provenance") == _FILING_NAME,
                    known_at=row.get("known_at"),
                )
            )
        self._by_ticker: dict[str, list[TickerSpan]] = defaultdict(list)
        self._by_security: dict[str, list[TickerSpan]] = defaultdict(list)
        self._filed_tickers: dict[str, set[str]] = {}
        self._history: dict[str, list[TickerSpan]] = defaultdict(list)  # no placeholders
        self._equity_ids: set[str] = set()  # ids with an equity span (#3080)
        # Spans that hold no ticker but shadow other companies' older spans.
        self._blockers: dict[str, list[TickerSpan]] = defaultdict(list)
        # An assigned span ended at its own delisting (#819): from its end on,
        # with no end, it shadows the other companies' spans it had
        # superseded (started before it), never a later one.
        self._vacated: dict[str, list[TickerSpan]] = defaultdict(list)
        cut: set[TickerSpan] = set()  # spans ended at their own delisting
        # #3056: per ticker, `(successor id, row day)` of every repair
        # successor's row (`<cik>@<date>`), for rule 7's stopped-before-filing cut.
        self._successor_rows: dict[str, list[tuple[str, date]]] = defaultdict(list)
        for sid, rows_of in by_security.items():
            if _SUCCESSOR_ID.fullmatch(sid):
                for row_of in rows_of:
                    self._successor_rows[row_of.ticker].append((sid, row_of.day))
        placeholder_spans: set[TickerSpan] = set()
        placeholder = same_day_listings = same_day_typos = kept_spans = unreadable = 0
        stopped_spans = accepted_spans = 0
        same_day_securities: set[str] = set()
        non_equity: dict[str, int] = defaultdict(int)
        for security_id, listed in by_security.items():
            listed.sort(key=_row_order)
            rows, pair_day, typos, ignored = _clean_rows(listed)
            same_day_typos += typos
            unreadable += ignored
            # #4103: the tickers the security's own rows name, before any change.
            self._filed_tickers[security_id] = {r.ticker for r in rows if r.kind == EQUITY}
            rows, applied, missed = _follow_changes(rows, changes_of.get(security_id, ()))
            followed += [(security_id, *change) for change in applied]
            unmatched += missed
            index = 0
            while index < len(rows):
                first = index
                start, ticker = rows[index].day, rows[index].ticker
                index += 1
                while index < len(rows) and rows[index].ticker == ticker:
                    index += 1  # the same ticker again (a second exchange): one span
                end = rows[index].day if index < len(rows) else None
                kinds = {r.kind for r in rows[first:index]}
                left, kept, stopped, accepted = None, False, False, False
                if kinds == {EQUITY}:
                    days = [r.day for r in rows[first:index]]
                    aliases = {(r.day, r.written) for r in rows[first:index] if r.written}
                    left, kept, stopped, accepted = self._own_delisting(
                        security_id, ticker, days, end, aliases
                    )
                span = TickerSpan(
                    security_id,
                    ticker,
                    start,
                    end if left is None else left,
                    filing_name=all(row.filing_name for row in rows[first:index]),
                )
                window: TickerSpan | None = None
                if kinds == {EQUITY}:
                    end_at = min(
                        (
                            (day, renamed, until)
                            for day, ended, renamed, until in ends_of.get(security_id, ())
                            if same_alpaca_symbol(ended, ticker)
                            and span.covers(day)
                            and start < day
                        ),
                        default=None,
                    )
                    if end_at is not None:
                        day, renamed, until = end_at
                        if until is not None:
                            last = until if span.end is None else min(until, span.end)
                            window = TickerSpan(
                                security_id, alpaca_symbol(renamed) or renamed, day, last
                            )
                        span = replace(span, end=day)
                        self._ends_applied += 1
                if left is not None:
                    cut.add(span)
                kept_spans += kept
                stopped_spans += stopped
                accepted_spans += accepted
                self._by_security[security_id].append(span)
                if _PLACEHOLDER in kinds:
                    placeholder += index - first
                    placeholder_spans.add(span)
                    continue
                self._history[security_id].append(span)
                if kinds == {EQUITY}:
                    self._equity_ids.add(security_id)
                if kinds != {EQUITY}:
                    kind = min(kinds - {EQUITY})
                    non_equity[kind] += index - first
                    self._blockers[ticker].append(span)
                elif pair_day is not None and start >= pair_day:
                    same_day_securities.add(security_id)
                    same_day_listings += index - first
                else:
                    self._by_ticker[ticker].append(span)
                if window is not None:  # #3471: the new ticker up to the sibling's row
                    self._by_security[security_id].append(window)
                    self._history[security_id].append(window)
                    self._by_ticker[window.ticker].append(window)
        # A repair successor's row duplicating its predecessor's (#874) holds
        # the ticker alone: the predecessor's span is dropped before any other
        # rule, so it is never a tie (rule 4) nor a rival claim (rule 6). The
        # contested rule still sees it, so a rename into the ticker counts.
        duplicated = {
            span
            for spans in self._by_ticker.values()
            for span in spans
            if any(
                o.start == span.start and _succeeds(o.security_id, span.security_id) for o in spans
            )
        }
        for spans in self._by_ticker.values():
            spans[:] = [span for span in spans if span not in duplicated]
        self._successor_cuts = _successor_cuts(listings)
        successor_cut = self._cut_at_successors(
            {sid: day for sid, (day, _) in self._successor_cuts.items()}, cut
        )
        later_class = {
            span
            for spans in self._by_ticker.values()
            for span in spans
            if any(_holds_before(other, span) for other in spans)
        }
        for spans in self._by_ticker.values():
            spans[:] = [span for span in spans if span not in later_class]
        for span in later_class:
            self._blockers[span.ticker].append(span)
        self._successors: set[TickerSpan] = set()  # #4102, filled by `_claim`
        claims = {
            span: claim
            for spans in self._by_ticker.values()
            for span in spans
            if (claim := self._claim(span, spans)) is not None
        }
        for spans in self._by_ticker.values():
            spans[:] = [span for span in spans if span not in claims]
        for span, (verdict, until) in claims.items():
            if verdict == _DISPUTED:  # shadows the holder until the claim may hold
                stop = until if span.end is None or (until and until < span.end) else span.end
                self._blockers[span.ticker].append(replace(span, end=stop))
            rivals = self._by_ticker[span.ticker]
            if (
                verdict == _DISPUTED  # a co-registrant never traded the ticker
                and until is not None
                and (span.end is None or until < span.end)
                and not any(other.start == until for other in rivals)  # no rule-4 tie
            ):
                held = replace(span, start=until)  # the claim waits for the holder
                rivals.append(held)
                own = self._by_security[span.security_id]
                own[own.index(span)] = held
        tie_spans = self._settle_ties(evidence)
        # Rule 8 (#1314): a span ends when another issuer takes its ticker.
        self._handovers: dict[str, list[Handover]] = defaultdict(list)  # by ticker
        self._handovers_of: dict[str, list[Handover]] = defaultdict(list)  # by security
        self._end_before_handover: dict[TickerSpan, date | None] = {}
        if last_bar is not None:
            if handover_sessions is None:  # `master.transfer_window_sessions`, from config
                raise ValueError("last_bar needs handover_sessions")
            self._hand_over(last_bar, handover_sessions, claims)
        # Rule 9 (#821, T187b): a successor's first span under the
        # predecessor's ticker starts on the predecessor's span end where that
        # is earlier than the successor's first listing row, so the sessions
        # between (today nobody's) are the successor's. Applied after rule 8,
        # whose cut is the predecessor's end for a hand-over with no Form 25.
        chain_early_starts = self._chain_spans()
        self._contested = frozenset(
            span
            for spans in self._by_ticker.values()
            for span in spans
            if any(
                other.security_id != span.security_id
                and other.start > span.start
                and self._live_at(span, other.start)  # #1696: overlapping only
                and self._renamed_into(other)
                for other in (*spans, *(d for d in duplicated if d.ticker == span.ticker))
            )
        )
        self._duplicated = frozenset(duplicated)  # the renamers `renamed_after` reads
        ambiguous = {
            span
            for spans in self._by_ticker.values()
            for span in spans
            if any(o.security_id != span.security_id and o.start == span.start for o in spans)
        }
        self._assigned_spans = frozenset(s for spans in self._by_ticker.values() for s in spans)
        self._ambiguous = frozenset(ambiguous)  # #4102, for `ResolverReport.unassigned`
        self._disputed = frozenset(span for span, (v, _) in claims.items() if v == _DISPUTED)
        # Only a span that still holds the ticker after rules 3 and 6 (a
        # claim held from its wait's end included) vacates it.
        cut_ends = {(span.security_id, span.ticker, span.end) for span in cut}
        ended = [
            span
            for span in self._assigned_spans
            if (span.security_id, span.ticker, span.end) in cut_ends
        ]
        for span in ended:
            self._vacated[span.ticker].append(span)
        for handovers in self._handovers.values():  # rule 8 vacates like rule 7
            for handover in handovers:
                self._vacated[handover.ticker].append(handover.span)
        self._leads: dict[str, list[RenameLead]] = defaultdict(list)  # by new ticker
        self._leads_of: dict[str, list[RenameLead]] = defaultdict(list)  # by security
        if rename_lead_days > 0:
            for security_id, own in self._by_security.items():
                for old, new in itertools.pairwise(own):
                    if (
                        old.ticker != new.ticker
                        and self._end_before_handover.get(old, old.end) == new.start
                        and old.start < new.start
                        and old in self._assigned_spans
                        and new in self._assigned_spans
                        and new not in self._contested
                    ):
                        start = max(old.start, new.start - timedelta(days=rename_lead_days))
                        lead = RenameLead(security_id, old.ticker, new.ticker, start, new.start)
                        self._leads[new.ticker].append(lead)
                        self._leads_of[security_id].append(lead)
        self._returns: dict[str, list[ReturnLead]] = defaultdict(list)  # by ticker
        self._returns_of: dict[str, list[ReturnLead]] = defaultdict(list)  # by security
        if evidence is not None:
            self._return_leads(followed, evidence)
        self._first_leads: dict[str, list[FirstSpanLead]] = defaultdict(list)  # by ticker
        self._first_lead_of: dict[str, FirstSpanLead] = {}  # by security
        first_span_refused, first_span_clipped = (
            self._first_span_leads(first_sessions, placeholder_spans, ambiguous)
            if first_sessions
            else (0, 0)
        )
        self.report = ResolverReport(
            placeholder=placeholder,
            non_equity=dict(non_equity),
            same_day_securities=len(same_day_securities),
            same_day_listings=same_day_listings,
            later_class_spans=len(later_class),
            ambiguous_spans=len(ambiguous),
            contested_spans=len(self._contested),
            co_registrant_spans=sum(v == _CO_REGISTRANT for v, _ in claims.values()),
            disputed_spans=sum(v == _DISPUTED for v, _ in claims.values()),
            subsidiary_spans=sum(v == _SUBSIDIARY for v, _ in claims.values()),
            successor_spans=len(self._successors),
            tie_spans=tie_spans,
            ended_spans=len(ended),
            same_day_typos=same_day_typos,
            kept_spans=kept_spans,
            successor_duplicates=len(duplicated),
            successor_cut_spans=successor_cut,
            unreadable=unreadable,
            stopped_spans=stopped_spans,
            accepted_relistings=accepted_spans,
            first_span_leads=len(self._first_lead_of),
            first_span_refused=first_span_refused,
            handover_spans=sum(len(h) for h in self._handovers.values()),
            first_span_clipped=first_span_clipped,
            symbol_changes_followed=len(followed),
            symbol_changes_unmatched=unmatched
            + sum(  # a change of a security with no listing row matches nothing
                not same_alpaca_symbol(old, new)
                for security_id, own in changes_of.items()
                if security_id not in by_security
                for _, old, new in own
            ),
            chain_early_starts=chain_early_starts,
            return_leads=sum(len(leads) for leads in self._returns.values()),
            filename_disputes=(
                self._filing_name_disputes(
                    listings,
                    evidence,
                    rename_lead_days=rename_lead_days,
                    accepted_relistings=accepted_relistings,
                    first_sessions=first_sessions,
                    class_symbols=class_symbols,
                    last_bar=last_bar,
                    handover_sessions=handover_sessions,
                    symbol_changes=changes,
                )
                if any(row.get("provenance") == _FILING_NAME for row in listings)
                else 0
            ),
        )
        late = {
            (security_id, day, old, new)
            for security_id, day, old, new in followed
            if self.resolve(alpaca_symbol(new) or new, day) != security_id
        }
        return late, followed

    def _settle_ties(self, evidence: RegistrantEvidence | None) -> int:
        """#4102: drop from each ticker's assigned spans those of a same-day
        pair of two other companies' securities that the share counts give to
        the other (`RegistrantEvidence.tie_winner`), so rule 4 never leaves a
        reporting registrant's ticker to no one for a late cover page's row
        beside it. The dropped span holds and shadows nothing. Returns how
        many were dropped."""
        if evidence is None:
            return 0
        dropped = 0
        for spans in self._by_ticker.values():
            starts: dict[date, set[str]] = defaultdict(set)
            for span in spans:
                starts[span.start].add(span.security_id)
            losers: set[tuple[str, date]] = set()
            for start, ids in starts.items():
                if len(ids) != 2:
                    continue
                one, other = sorted(ids)
                if _same_issuer(one, other):
                    continue
                winner = evidence.tie_winner(one, other, start)
                if winner is not None:
                    losers.add((other if winner == one else one, start))
            if losers:
                kept = [span for span in spans if (span.security_id, span.start) not in losers]
                dropped += len(spans) - len(kept)
                spans[:] = kept
        return dropped

    def _return_leads(
        self, followed: Sequence[tuple[str, date, str, str]], evidence: RegistrantEvidence
    ) -> None:
        """#4103: a return lead for each followed change `(security_id, day,
        old, new)` that ended the security's assigned span under `old` on
        `day` and started its assigned span under `new` there, when the
        security never filed under `new` (Alpaca's symbol alone: a
        bankruptcy `Q`, a suffix), no later span of `old` (its own or another
        issuer's, of any kind but placeholder) starts on or after `day`, and
        its company filed a share count after `day` and is not quiet at the
        run (`RegistrantEvidence.files_since`), and Alpaca's assets snapshot
        known at the run lists `old` active and tradable on an exchange of
        the list (`RegistrantEvidence.listed_symbols`) while no asset of it
        carries `new` (`RegistrantEvidence.asset_symbols`): the change was a
        stage, undone, not a rename (Howard Hughes' `HHC -> HHH` is not), and
        `old` is not another issuer's while the asset still trades as `new`
        (`HLTH -> HLTHQ`, HLTHQ still on OTC). Vroom's `VRM -> VRMMQ`
        (2024-12-02), then `VRM` again on NASDAQ after the reorganisation."""
        starts: dict[str, list[TickerSpan]] = defaultdict(list)
        for history in self._history.values():
            for span in history:
                starts[span.ticker].append(span)
        for security_id, day, old, new in followed:
            own = self._by_security.get(security_id, [])
            ended = next(
                (
                    span
                    for span in own
                    if same_alpaca_symbol(span.ticker, old)
                    and span.end == day
                    and span in self._assigned_spans
                ),
                None,
            )
            if ended is None or any(
                same_alpaca_symbol(ticker, new)
                for ticker in self._filed_tickers.get(security_id, ())
            ):
                continue
            if not any(
                span.start == day
                and same_alpaca_symbol(span.ticker, new)
                and span in self._assigned_spans
                for span in own
            ):
                continue
            if any(span.start >= day for span in starts.get(ended.ticker, [])):
                continue  # a later span of the old symbol: the master knows its holder
            if not evidence.files_since(security_id, day):
                continue
            if alpaca_symbol(ended.ticker) not in evidence.listed_symbols:
                continue  # Alpaca does not list the old symbol today
            if alpaca_symbol(new) in evidence.asset_symbols:
                continue  # the asset still trades as `new`: `old` is another's
            lead = ReturnLead(security_id, ended.ticker, day)
            self._returns[ended.ticker].append(lead)
            self._returns_of[security_id].append(lead)

    def returned_from(self, security_id: str, ticker: str) -> date | None:
        """The first day `ticker` leads back to `security_id` by a return
        lead (#4103), or `None`: `AlpacaPriceSource.bars` asks it without
        `asof` from then, Alpaca's symbol today being the relisted line."""
        return min(
            (lead.start for lead in self._returns_of.get(security_id, []) if lead.ticker == ticker),
            default=None,
        )

    def _takes(self, base: ListingResolver, change: tuple[str, date, str, str]) -> bool:
        """True when following `change` (`security_id`, day, old, new) gives
        a session of its old or new ticker, from its day to the run's day,
        to other than the security `base` (the listings alone) gave it to,
        when `base` gave it to another security (#1696), or takes from its
        own security a session of its new ticker `base` gave it (#1728)."""
        security_id, day, old, new = change
        tickers = {alpaca_symbol(t) or t for t in (old, new)}
        added = alpaca_symbol(new) or new
        for session in _sessions_through(day, self.run_day):
            for ticker in tickers:
                before = base.resolve(ticker, session) or base.lead(ticker, session)
                after = self.resolve(ticker, session) or self.lead(ticker, session)
                if before not in (None, security_id) and before != after:
                    return True
                # #1728: nor may it cost its own security a session of the new
                # ticker the listings gave it (the span the change starts on
                # its day can precede a rival's lagging span of the ticker and
                # win the latest-start rule against the security's own cover
                # page). The old ticker's sessions from the day are dropped by
                # design, so only the new ticker is judged.
                if ticker == added and before == security_id and after != security_id:
                    return True
        return False

    def _hand_over(
        self,
        last_bar: LastBar,
        handover_sessions: int,
        claims: Mapping[TickerSpan, tuple[str, date | None]],
    ) -> None:
        """Rule 8 (#1314, spec): end each assigned span S of T on the
        session after its last bar L before D, the start of the first span
        of T of another company (non-placeholder, any kind) inside S's span,
        when D's span is no co-registrant or disputed claim on S (rule 6
        without rule 8) and more than `handover_sessions` sessions lie
        strictly between L and D (#847's stopped-line test)."""
        others: dict[str, list[TickerSpan]] = defaultdict(list)
        for history in self._history.values():
            for span in history:
                others[span.ticker].append(span)
        for ticker, spans in self._by_ticker.items():
            for index, span in enumerate(list(spans)):
                after = [
                    other
                    for other in others[ticker]
                    if not _same_issuer(other.security_id, span.security_id)
                    and span.start < other.start
                    and (span.end is None or other.start < span.end)
                ]
                if not after:
                    continue
                taken = min(other.start for other in after)
                if any(
                    other.security_id != span.security_id
                    and _same_issuer(other.security_id, span.security_id)
                    and span.start < other.start <= taken
                    for other in others[ticker]
                ):
                    continue  # its own company carries on under T: S's bars stop for that
                if any(
                    other.start == taken and other in claims and self._wait(span, other)
                    for other in after
                ):
                    continue  # a claim on a holder that has not left: rule 6 decides
                last = last_bar(span.security_id, span.start, taken)
                if last is None or (
                    _sessions_between(last, taken, handover_sessions + 1) <= handover_sessions
                ):
                    continue
                handed = next_session(last)
                cut = replace(span, end=handed)
                spans[index] = cut
                own = self._by_security[span.security_id]
                own[own.index(span)] = cut
                history = self._history[span.security_id]
                if span in history:
                    history[history.index(span)] = cut
                self._end_before_handover[cut] = span.end
                handover = Handover(span.security_id, ticker, handed, taken, cut)
                self._handovers[ticker].append(handover)
                self._handovers_of[span.security_id].append(handover)

    def _chain_spans(self) -> int:
        """Rule 9 (#821, T187b): for each chain known at the run, extend the
        successor's first span under the predecessor's ticker back to the
        predecessor's span end where that is earlier than the successor's
        first listing row, and return how many spans moved. The predecessor's
        end is its rule-8 cut where rule 8 cut it (a hand-over with no Form
        25), else its own rule-7 end; a predecessor whose span runs to the
        successor's row (`None` or not earlier) moves nothing. An id with no
        assigned span, a successor with no span of the ticker, and a
        predecessor whose span is not its last are passed over."""
        assigned = {span for spans in self._by_ticker.values() for span in spans}
        self._chain_windows: dict[str, list[ChainWindow]] = defaultdict(list)
        moved = 0
        for predecessor, successor in self._chains:
            own = [span for span in self._by_security.get(predecessor, []) if span in assigned]
            successor_spans = [
                span for span in self._by_security.get(successor, []) if span in assigned
            ]
            if not own or not successor_spans:
                continue
            last = max(own, key=lambda span: span.start)
            # Rule 7's end where the predecessor has one (a Form 25's effective day,
            # or the day after its end_session); else rule 8's cut (a hand-over with
            # no Form 25), the span's own end as the resolver left it.
            end = self._end_before_handover.get(last) or last.end
            first = next(
                (
                    span
                    for span in sorted(successor_spans, key=lambda span: span.start)
                    if span.ticker == last.ticker
                ),
                None,
            )
            if end is None or first is None or first.start <= end:
                continue
            self._replace_span(first, replace(first, start=end))
            self._chain_windows[successor].append(
                ChainWindow(successor, last.ticker, end, first.start)
            )
            moved += 1
        return moved

    def chain_windows(self, security_id: str) -> tuple[ChainWindow, ...]:
        """The rule-9 windows (#821, T187b) `security_id` gained as a chained
        successor: each `[start, end)` of a ticker, between its predecessor's
        span end and its own first listing row, that now resolves to it."""
        return tuple(self._chain_windows.get(security_id, ()))

    def _replace_span(self, old: TickerSpan, new: TickerSpan) -> None:
        """Replace `old` with `new` in the resolver's span indexes."""
        for group in (
            self._by_ticker.get(old.ticker, []),
            self._by_security.get(old.security_id, []),
            self._history.get(old.security_id, []),
        ):
            for index, span in enumerate(group):
                if span is old:
                    group[index] = new

    def handovers(self, security_id: str) -> tuple[Handover, ...]:
        """`security_id`'s rule-8 windows (#1314): each `[start, end)` of
        a ticker it held until another issuer took it, which resolves to it
        no more."""
        return tuple(self._handovers_of.get(security_id, ()))

    def _cut_at_successors(self, cuts: Mapping[str, date], cut: set[TickerSpan]) -> int:
        """End each old id's assigned equity spans at its repair successor's
        first listing day (#3474, `_successor_cuts`): a span live on that day
        ends there and vacates its ticker like a span ended at its own
        delisting (added to `cut`), and a span starting on or after it holds
        nothing. From that day the company's bars are the successor's, the
        ownership `health`'s `old_id_bars_after_successor` reads, so neither
        an ingest nor `repair.repair_resolution` keeps a bar under the old id
        through a symbol-change span (VLDXD, GRIF) nothing else ends. Returns
        the spans changed."""
        changed = 0
        for spans in self._by_ticker.values():
            kept: list[TickerSpan] = []
            for span in spans:
                day = cuts.get(span.security_id)
                if day is None or not (span.end is None or span.end > day):
                    kept.append(span)
                    continue
                changed += 1
                own = self._by_security[span.security_id]
                history = self._history[span.security_id]
                if span.start >= day:  # the successor's sessions only: holds nothing
                    continue
                ended = replace(span, end=day)
                own[own.index(span)] = ended
                if span in history:
                    history[history.index(span)] = ended
                cut.discard(span)
                cut.add(ended)
                kept.append(ended)
            spans[:] = kept
        return changed

    def successor_from(self, security_id: str, session: date) -> str | None:
        """The repair successor that owns `security_id`'s bars on `session`
        (#3474, `_successor_cuts`): its earliest same-class successor when
        `session` is on or after that successor's first listing day, else
        `None`."""
        cut = self._successor_cuts.get(security_id)
        return cut[1] if cut is not None and session >= cut[0] else None

    def fill_resolve(self, ticker: str, session: date) -> str | None:
        """`resolve` for a `--fill-holes` refetch (#1314, rule 8 "Store
        holes"): a session of a rule-8 window of `ticker` resolves to the
        security whose span was cut, as if rule 8 had not cut it, never to
        another span or a lead, and only where `resolve` gives the session to
        no one."""
        resolved = self.resolve(ticker, session)
        if resolved is not None:
            return resolved
        owners = {
            h.security_id for h in self._handovers.get(ticker, []) if h.start <= session < h.end
        }
        return owners.pop() if len(owners) == 1 else None

    def _first_span_leads(
        self,
        first_sessions: Mapping[str, date],
        placeholder_spans: Collection[TickerSpan],
        ambiguous: Collection[TickerSpan],
    ) -> tuple[int, int]:
        """Record each security's `FirstSpanLead` (#974, module docstring)
        and return how many were refused for a reused ticker and how many
        were clipped to a rule-8 window (#1314): a first span starting where
        another security's span of the ticker was handed over (`D`) leads
        only from `max(first session, H)`, and the refusal test runs over
        that window. Placeholder
        spans are passed over; an `ambiguous` first span (rule 4: a tie the
        master refuses to assign) leads to nothing. A class id that is its
        company's only equity id leads from its company's first session
        when that is earlier (`_lead_floor`, #3080)."""
        others: dict[str, list[TickerSpan]] = defaultdict(list)  # every non-placeholder span
        for history in self._history.values():
            for other in history:
                others[other.ticker].append(other)
        company_first: dict[str, date] = {}
        for sid, day in first_sessions.items():
            company = _company(sid)
            if company not in company_first or day < company_first[company]:
                company_first[company] = day
        equity_of: Counter[str] = Counter(_issuer(sid) for sid in self._equity_ids)
        refused = clipped = 0
        for security_id, own in self._by_security.items():
            first_session = _lead_floor(
                security_id, first_sessions, company_first, equity_of, self._equity_ids
            )
            first = next((s for s in own if s not in placeholder_spans), None)
            if (
                first_session is None
                or first is None
                or first in ambiguous
                or first not in self._assigned_spans
                or first in self._contested
                or first.start <= first_session
            ):
                continue
            start = first_session
            starts = {first.start} | {  # a held claim's copy starts later (rule 6)
                o.start for o in self._history[security_id] if o.ticker == first.ticker
            }
            handed = [
                h.start
                for h in self._handovers.get(first.ticker, [])
                if h.end in starts and h.security_id != security_id
            ]
            clip = bool(handed) and max(handed) > start
            if clip:
                start = max(handed)
            lead = FirstSpanLead(security_id, first.ticker, start, first.start)
            if any(
                other.security_id != security_id and _covers_a_session(other, lead.start, lead.end)
                for other in others[first.ticker]
            ):
                refused += 1  # a reuse the master knows of: no lead at all
                continue
            self._first_leads[lead.ticker].append(lead)
            self._first_lead_of[security_id] = lead
            clipped += clip
        return refused, clipped

    def _filing_name_disputes(
        self,
        listings: Iterable[Mapping[str, Any]],
        evidence: RegistrantEvidence | None,
        *,
        rename_lead_days: int,
        accepted_relistings: Collection[str],
        first_sessions: Mapping[str, date] | None,
        class_symbols: Mapping[str, str] | None,
        last_bar: LastBar | None,
        handover_sessions: int | None,
        symbol_changes: Sequence[tuple[str, date, str, str]],
    ) -> int:
        """`filename_disputes` (#1597): the XNYS sessions, known at the run,
        on which another security loses a ticker to this resolver's
        `filing_name` spans. Measured against the resolution the same
        listings give without the `filing_name` rows (the merge base, built
        here as `base`), over every day the resolution of an involved ticker
        can change on up to the run's day (`evidence.as_of`, else today's):
        a span's start or end, a shadow's end, a hand-over window or a lead's
        window, so the owner changes between consecutive such days alone.
        Sessions the merge base resolved to no security are nobody's loss
        and are not counted, nor is the winning span's own security."""
        base = ListingResolver(
            (row for row in listings if row.get("provenance") != _FILING_NAME),
            evidence,
            rename_lead_days=rename_lead_days,
            accepted_relistings=accepted_relistings,
            first_sessions=first_sessions,
            class_symbols=class_symbols,
            last_bar=last_bar,
            handover_sessions=handover_sessions,
            symbol_changes=(
                {"security_id": s, "process_date": d, "old_symbol": o, "new_symbol": n}
                for s, d, o, n in symbol_changes
            ),
        )
        # A claim or later-class span that never holds the ticker (a
        # co-registrant claim, rule 6) changes no other security's
        # resolution: only an assigned span, a shadow and a vacated span do.
        tickers = {
            span.ticker
            for spans in (
                self._by_ticker,
                self._blockers,
                self._vacated,
            )
            for group in spans.values()
            for span in group
            if span.filing_name
        }
        # A rename answers on both of its tickers' resolutions, so the
        # comparison reaches both ends of every rename whose old ticker a
        # `filing_name` span takes: the renamer's sessions under the new
        # ticker are a lead's, and taking the old ticker refuses it (#1597).
        # A lead is filed under its new ticker, so the other end is found by
        # every rename incident on the ticker.
        involved: set[str] = set()
        queue = sorted(tickers)
        while queue:
            ticker = queue.pop()
            if ticker in involved:
                continue
            involved.add(ticker)
            queue.extend(
                {
                    other
                    for leads in (self._leads, base._leads)
                    for group in leads.values()
                    for lead in group
                    if ticker in (lead.old, lead.new)
                    for other in (lead.old, lead.new)
                }
                - involved
            )
        days: set[date] = set()
        for ticker in involved:
            days |= self._resolution_days(ticker)
            days |= base._resolution_days(ticker)
        horizon = self.run_day + timedelta(days=1)
        disputes = 0
        # The run's day closes the last interval, where an open-ended span's
        # resolution runs on to it.
        for first, following in itertools.pairwise([*sorted(days), horizon]):
            if first >= horizon:
                break
            last = min(following, horizon)
            for ticker in involved:
                mine = self._owner(ticker, first)
                theirs = base._owner(ticker, first)
                if mine != theirs and theirs is not None:
                    disputes += _sessions_in(first, last)
        return disputes

    def _resolution_days(self, ticker: str) -> set[date]:
        """Every day the resolution of `ticker` can change on (#1597): the
        starts and ends of its assigned spans, of the spans that shadow its
        span and of the spans its ends vacated, its hand-over windows and
        its leads' windows."""
        days: set[date] = set()
        for span in (
            *self._by_ticker.get(ticker, ()),
            *self._blockers.get(ticker, ()),
            *self._vacated.get(ticker, ()),
        ):
            days.add(span.start)
            if span.end is not None:
                days.add(span.end)
        for handover in self._handovers.get(ticker, ()):
            days.update((handover.start, handover.end))
        for lead in (*self._leads.get(ticker, ()), *self._first_leads.get(ticker, ())):
            days.update((lead.start, lead.end))
        return days

    def _owner(self, ticker: str, session: date) -> str | None:
        """Who `ticker` resolves or leads to on `session` (#1597: the
        security a backfill bar under `ticker` on `session` belongs to)."""
        owner = self.resolve(ticker, session)
        return owner if owner is not None else self.lead(ticker, session)

    @property
    def run_day(self) -> date:
        """The day this resolver reads bars to (#1597): the evidence's
        `as_of` — the run's day, everything known at it — or today's with
        no evidence. The dispute count's horizon and the collision probe's
        horizon are both this day."""
        return self._evidence.as_of if self._evidence is not None else datetime.now(UTC).date()

    def filing_name_spans(self, security_id: str, ticker: str) -> tuple[TickerSpan, ...]:
        """`security_id`'s assigned spans of `ticker` every one of whose
        listing rows was read from a filing's own file names (#1597): the
        only spans the backfill's collision count judges."""
        return tuple(
            span
            for span in self._by_security.get(security_id, ())
            if span.ticker == ticker and span.filing_name and self._assigned(span)
        )

    def _own_delisting(
        self,
        security_id: str,
        ticker: str,
        days: Sequence[date],
        end: date | None,
        aliases: Collection[tuple[date, str]] = (),
    ) -> tuple[date | None, bool, bool, bool]:
        """`(left, kept, stopped, accepted)` for an equity span of `security_id` under `ticker`
        whose rows are on `days` (sorted), until `end` (#819). `aliases`
        are `(day, ticker)` of the span's unreadable rows read as `ticker`
        (#844): a delisted listing under one of them is a listing of the
        span too.

        `left` is the day the span stops holding its ticker because its own
        listing was delisted: the earliest effective day, inside the span,
        of a delisted equity listing of that ticker that is the span's last
        row, or (#847) whose line had stopped trading before the span's
        next row (`RegistrantEvidence.stopped_before`: a cover page filed
        after going private); else `None`. A delisted listing followed by
        another row of the span while the line still traded (a late cover
        page, a relisting, a transfer outside the transfer window, a
        reorganized security's new row) never ends it: the security went on
        trading under the ticker. `kept` is true when such a listing is
        what the span ran on through, `stopped` when a stopped line is
        what ends it. (#943) For an id on `accepted_relistings` a stopped
        line never ends the span (the later row keeps it, as before #847);
        `accepted` is true when that is what kept it."""
        if self._evidence is None:
            return None, False, False, False
        start, last = days[0], days[-1]
        evidence = self._evidence
        accepted = False

        def ends(valid_from: date, listed: str, day: date) -> bool:
            nonlocal accepted
            if valid_from == last:
                return True
            following = min((d for d in days if d > valid_from), default=None)
            if following is None:
                return True
            if not evidence.stopped_before(security_id, valid_from, listed, following, day):
                return False
            if security_id in self._accepted:  # the owner's accepted relisting (#943)
                accepted = True
                return False
            return True

        def stopped_day(valid_from: date, listed: str, day: date) -> date:
            # #3056: a line that stopped before its Form 25 was filed ends
            # the session after its last bar, never before the span starts,
            # but only when a successor of its company lists the ticker
            # later (the prints after the gap are the new equity's): a
            # halted line's own last prints stay on it.
            stop = evidence.stopped_at(security_id, valid_from, listed)
            if stop is None or not any(
                later > stop and _succeeds(other, security_id)
                for other, later in self._successor_rows.get(ticker, ())
            ):
                return day
            return max(min(day, stop), next_session(start))

        inside = [
            (stopped_day(valid_from, listed, day), True, valid_from < last)
            if ends(valid_from, listed, day)
            else (day, False, valid_from < last)
            for valid_from, listed, day in evidence.delisted_listings.get(security_id, ())
            if (listed == ticker or (valid_from, listed) in aliases)
            and start <= valid_from
            and start < day
            and (end is None or day < end)
        ]
        left = min((day for day, cut, _ in inside if cut), default=None)
        kept = any(not cut for _, cut, _ in inside)
        stopped = any(cut and day == left and later for day, cut, later in inside)
        return left, kept, stopped, accepted

    def _claim(
        self, span: TickerSpan, spans: Sequence[TickerSpan]
    ) -> tuple[str, date | None] | None:
        """`(verdict, until)` when `span` starts while another company's
        span in `spans` holds the ticker and that holder has not left it
        (see the module docstring); `None` when there is no claim.
        `_DISPUTED` if any such holder makes it so, else `_CO_REGISTRANT`;
        `until` is the last day any such holder's wait ends (the earlier of
        its span's end and its leaving), `None` while one has no end."""
        waits = [
            wait
            for holder in spans
            if _company(holder.security_id) != _company(span.security_id)
            and holder.start < span.start
            and holder.covers(span.start)
            and (wait := self._wait(holder, span)) is not None
        ]
        if not waits:
            return None
        if all(verdict == _SUCCESSOR for verdict, _ in waits):
            self._successors.add(span)  # #4102: the newer span wins, as without evidence
            return None
        waits = [wait for wait in waits if wait[0] != _SUCCESSOR]
        ends = [until for _, until in waits]
        until = None if None in ends else max(end for end in ends if end is not None)
        verdicts = {verdict for verdict, _ in waits}
        if _DISPUTED in verdicts:
            return _DISPUTED, until
        return (_CO_REGISTRANT if _CO_REGISTRANT in verdicts else _SUBSIDIARY), until

    def _wait(self, holder: TickerSpan, claimant: TickerSpan) -> tuple[str, date | None] | None:
        """The claim `claimant` makes on `holder`'s ticker, or `None` when
        the evidence is silent on the holder or shows it left by the
        claimant's start. On a holder that has not left and still lists the
        ticker (no later row ends its span), with no shared count, the share
        counts may settle it (#4102,
        `RegistrantEvidence.settle`): `_SUBSIDIARY` (the holder keeps it, as
        from a co-registrant) or `_SUCCESSOR` (the claimant holds it from its
        start); else it is `_DISPUTED`."""
        evidence = self._evidence
        if evidence is None or not evidence.knows(holder.security_id):
            return None  # no evidence: the newer span wins, as under #735
        left = evidence.left_on(holder.security_id, holder.start)
        if left is not None and left <= claimant.start:
            return None  # a successor or a reuse
        ends = [day for day in (holder.end, left) if day is not None]
        until = min(ends, default=None)
        if left is None and evidence.same_count(
            holder.security_id, claimant.security_id, claimant.start
        ):
            return _CO_REGISTRANT, until
        if left is None and holder.end is None:  # a count after a move is the new ticker's
            settled = evidence.settle(holder.security_id, claimant.security_id, claimant.start)
            if settled == holder.security_id:
                return _SUBSIDIARY, until
            if settled == claimant.security_id:
                return _SUCCESSOR, None
        return _DISPUTED, until

    def _live_at(self, span: TickerSpan, day: date) -> bool:
        """True when `span`, as its listings run (before a rule-8 hand-over
        cut its end, #1314), is still live on `day`."""
        end = self._end_before_handover.get(span, span.end)
        return end is None or day < end

    def renamed_after(self, security_id: str, ticker: str) -> bool:
        """True when another security arrived at `ticker` through a rename
        after one of `security_id`'s assigned spans of it started (#1696):
        a span the contested rule no longer covers once it ended first, so
        a request without `asof` would serve the renamer's history there."""
        own = [
            span
            for span in self._by_security.get(security_id, [])
            if span.ticker == ticker and self._assigned(span)
        ]
        return any(
            other.security_id != security_id
            and other.start > span.start
            and self._renamed_into(other)
            for span in own
            for other in (
                *self._by_ticker.get(ticker, []),
                *(d for d in self._duplicated if d.ticker == ticker),
            )
        )

    def resolve_action(self, ticker: str, session: date) -> str | None:
        """`resolve` for a corporate action (#1696): `None` on a span a later
        renamer of another company took the ticker after (`renamed_after`).
        Actions are fetched without `asof`, so Alpaca may list the renamer's
        own pre-rename actions under the ticker on the old holder's dates;
        such a span takes no action, as while the contested rule covered it."""
        owner = self.resolve(ticker, session)
        if owner is not None and self.renamed_after(owner, ticker):
            return None
        return owner

    def action_alias(self, ticker: str, session: date) -> str | None:
        """The security whose pre-rename symbol `ticker` was on `session`, for
        a corporate action only (#3054), or `None`.

        Actions are asked without `asof` and an action row carries the symbol
        of its day, so a security whose only ticker evidence before a rename
        is the new ticker back-dated never gets its old symbol's actions. A
        stored name change `old -> new` on P of security X gives X the rows
        of `old` on a session before P when: P is X's first stored change
        after the session and `old` its old symbol; X is held for actions on
        the session (`resolve_action` or its first-span lead) under the new
        symbol of one of its changes after the session (the back-dated
        ticker); no security resolves or leads `ticker` that session; and
        exactly one security qualifies. The identity is the master's at the
        run, as for a first-span lead; an action's timing is unchanged."""
        if self.resolve(ticker, session) is not None:
            return None
        if self.lead(ticker, session, actions=True) is not None:
            return None
        owners = {
            security_id
            for security_id in self._alias_by_old.get(ticker, ())
            if self._alias_of(security_id, session) == ticker
        }
        return owners.pop() if len(owners) == 1 else None

    def _alias_of(self, security_id: str, session: date) -> str | None:
        if self._alias_floor is not None:
            floor = self._alias_floor.get(security_id)
            if floor is None or session < floor:
                return None  # before the security's first filing: not its symbol yet
        changes = self._alias_changes.get(security_id, ())
        later = [change for change in changes if change[0] > session]
        if not later:
            return None
        if not any(
            self._held_under(security_id, new, session)
            and self.backdated(security_id, new, session)
            for _, _, new in later
        ):
            return None
        return later[0][1]

    def backdated(self, security_id: str, ticker: str, session: date) -> bool:
        """True if the master's only evidence that `security_id` traded as
        `ticker` on `session` is back-dated (#3054): its first-span lead
        covers the session under `ticker`, or its latest listing row on or
        before the session is a `snapshot_static` row under `ticker` (today's
        ticker dated back). A filing-backed row is the ticker of its day."""
        first = self._first_lead_of.get(security_id)
        if (
            first is not None
            and same_alpaca_symbol(first.ticker, ticker)
            and first.start <= session < first.end
        ):
            return True
        rows = [item for item in self._listing_rows.get(security_id, ()) if item[0] <= session]
        if not rows:
            return False
        latest = max(item[0] for item in rows)
        today = [item for item in rows if item[0] == latest]
        return all(
            same_alpaca_symbol(listed, ticker) and provenance == _SNAPSHOT_STATIC
            for _, listed, provenance in today
        )

    def _held_under(self, security_id: str, symbol: str, session: date) -> bool:
        """True if `security_id` holds `symbol` for actions on `session`."""
        if any(
            same_alpaca_symbol(span.ticker, symbol)
            and span.covers(session)
            and self._assigned(span)
            and self.resolve_action(span.ticker, session) == security_id
            for span in self._by_security.get(security_id, [])
        ):
            return True
        first = self._first_lead_of.get(security_id)
        return (
            first is not None
            and same_alpaca_symbol(first.ticker, symbol)
            and first.start <= session < first.end
            and self.lead(first.ticker, session, actions=True) == security_id
        )

    def alias_symbols(self, security_id: str, start: date, end: date) -> list[str]:
        """The old symbols `action_alias` may answer for `security_id` on a
        session in `[start, end]` (#3054): those of its stored changes after
        `start`, in process-date order; `[]` without any."""
        out: list[str] = []
        for day, old_symbol, _ in self._alias_changes.get(security_id, ()):
            if day > start and old_symbol not in out:
                out.append(old_symbol)
        return out

    def _renamed_into(self, span: TickerSpan) -> bool:
        """True if `span`'s security traded under another ticker before it."""
        return any(
            earlier.start < span.start and earlier.ticker != span.ticker
            for earlier in self._history[span.security_id]
        )

    @property
    def contested_spans(self) -> tuple[TickerSpan, ...]:
        """Spans whose rows are not assigned (see the module docstring)."""
        return tuple(sorted(self._contested, key=lambda s: (s.ticker, s.start)))

    def resolve(self, ticker: str, session: date) -> str | None:
        """The security trading under `ticker` on `session`, or `None` when
        none does; when the span holding it is contested or shares its start
        with another security's span (ambiguous); or when another company's
        span that holds no ticker (non-equity or later-class) started on or
        after it and is live: an older company never gets the bars of a
        newer listing just because that listing is left out."""
        live = [span for span in self._by_ticker.get(ticker, []) if span.covers(session)]
        if not live:
            return None
        latest = max(span.start for span in live)
        winners = [span for span in live if span.start == latest]
        owners = {span.security_id for span in winners}
        if len(owners) > 1 or any(span in self._contested for span in winners):
            return None
        owner = owners.pop()
        if any(
            block.start >= latest
            and block.covers(session)
            and _company(block.security_id) != _company(owner)
            for block in self._blockers.get(ticker, [])
        ) or any(
            latest < gone.start
            and gone.end is not None
            and gone.end <= session
            and _company(gone.security_id) != _company(owner)
            for gone in self._vacated.get(ticker, [])
        ):
            return None
        return owner

    def lead(self, ticker: str, session: date, *, actions: bool = False) -> str | None:
        """The security whose rename lead (#843) or first-span lead (#974)
        covers `ticker` on `session`, or `None`: only while `resolve` gives
        the ticker to no one, a rename lead only while the old ticker
        resolves to no other security (a reuse the master knows of is
        #869's), and only one security's lead of either kind. With
        `actions` (corporate actions) only a first-span lead answers. A
        caller assigns a bar only where the security has no row under its
        own symbols that session (`parse_bars`)."""
        first = {
            lead.security_id
            for lead in self._first_leads.get(ticker, [])
            if lead.start <= session < lead.end
        }
        first |= {  # #4103: a return lead takes actions too (no second symbol serves them)
            lead.security_id for lead in self._returns.get(ticker, []) if lead.start <= session
        }
        owners = first | {
            lead.security_id
            for lead in self._leads.get(ticker, [])
            if lead.start <= session < lead.end
            and self.resolve(lead.old, session) in (None, lead.security_id)
        }
        if len(owners) != 1 or self.resolve(ticker, session) is not None:
            return None
        owner = owners.pop()
        return owner if not actions or owner in first else None

    def holds(self, security_id: str, session: date, *, actions: bool = False) -> bool:
        """True when some ticker resolves to `security_id` on `session`, or
        leads to it: for bars a rename lead (#843) or a first-span lead
        (#974), with `actions` the first-span lead only. A row of it on that
        session is one this resolver would assign."""
        if any(
            span.covers(session)
            and self._assigned(span)
            and (self.resolve_action if actions else self.resolve)(span.ticker, session)
            == security_id
            for span in self._by_security.get(security_id, [])
        ):
            return True
        first = self._first_lead_of.get(security_id)
        if (
            first is not None
            and first.start <= session < first.end
            and self.lead(first.ticker, session, actions=actions) == security_id
        ):
            return True
        if any(
            back.start <= session
            and self.lead(back.ticker, session, actions=actions) == security_id
            for back in self._returns_of.get(security_id, [])
        ):
            return True  # #4103
        return not actions and any(
            rename.start <= session < rename.end and self.lead(rename.new, session) == security_id
            for rename in self._leads_of.get(security_id, [])
        )

    def symbols(
        self, security_id: str, start: date, end: date, *, handovers: bool = False
    ) -> list[str]:
        """Every ticker `security_id` traded under at some day in
        `[start, end]`, in span order; `[]` for an unknown id. With
        `handovers` (a `--fill-holes` refetch, #1314) also the ticker of
        each rule-8 window meeting the range."""
        out: list[str] = []
        for span in self._by_security.get(security_id, []):
            overlaps = span.start <= end and (span.end is None or start < span.end)
            if overlaps and span.ticker not in out and self._assigned(span):
                out.append(span.ticker)
        for lead in self._leads_of.get(security_id, []):  # #843: the new symbol too
            if lead.start <= end and start < lead.end and lead.new not in out:
                out.append(lead.new)
        for back in self._returns_of.get(security_id, []):  # #4103: the old symbol again
            if back.start <= end and back.ticker not in out:
                out.append(back.ticker)
        first = self._first_lead_of.get(security_id)  # #974: before every span
        if (
            first is not None
            and first.start <= end
            and start < first.end
            and first.ticker not in out
        ):
            out.insert(0, first.ticker)
        if handovers:
            for handover in self._handovers_of.get(security_id, []):
                meets = handover.start <= end and start < handover.end
                if meets and handover.ticker not in out:
                    out.append(handover.ticker)
        return out

    def asof(self, security_id: str, ticker: str, offset_days: int) -> date | None:
        """The `asof` day to ask Alpaca for `security_id`'s bars under
        `ticker` (#1314), or `None` when a request without one names it:
        its last assigned span of `ticker` has no end and no other
        company's span of the ticker (assigned or shadowing) starts on or
        after it. Otherwise `offset_days` after its first assigned span of
        `ticker` starts, kept inside that span (before its end and before
        another company's next span of the ticker starts): Alpaca maps the
        symbol to the company that held it that day, not today's holder.
        `None` too for a ticker the security has no assigned span of."""
        own = sorted(
            (
                span
                for span in self._by_security.get(security_id, [])
                if span.ticker == ticker and self._assigned(span)
            ),
            key=lambda span: span.start,
        )
        if not own:
            return None
        rivals = [
            span.start
            for span in (*self._by_ticker.get(ticker, []), *self._blockers.get(ticker, []))
            if _company(span.security_id) != _company(security_id)
        ]
        last = own[-1]
        if last.end is None and not any(start >= last.start for start in rivals):
            return None
        first = own[0]
        bounds = [start for start in rivals if start > first.start]
        if first.end is not None:
            bounds.append(first.end)
        day = first.start + timedelta(days=offset_days)
        if bounds and day >= min(bounds):
            day = max(first.start, min(bounds) - timedelta(days=1))
        return day

    def since(self, security_id: str, ticker: str) -> date | None:
        """The first day `ticker` resolves or leads to `security_id`: the
        start of its first span of the ticker, or of a rename lead (#843)
        or first-span lead (#974) under it, if earlier; `None` when none."""
        starts = [
            span.start
            for span in self._by_security.get(security_id, [])
            if span.ticker == ticker and self._assigned(span)
        ]
        starts += [lead.start for lead in self._leads_of.get(security_id, []) if lead.new == ticker]
        first = self._first_lead_of.get(security_id)
        if first is not None and first.ticker == ticker:
            starts.append(first.start)
        return min(starts, default=None)

    def _assigned(self, span: TickerSpan) -> bool:
        return span in self._assigned_spans

    def knows(self, security_id: str) -> bool:
        """True for any security with a listing row, assigned or not."""
        return security_id in self._by_security

    def first_span_lead(self, security_id: str) -> FirstSpanLead | None:
        """`security_id`'s recorded `FirstSpanLead` (#974), or `None` when
        it has none: no first session, its first span refused for a reused
        ticker, an ambiguous or contested first span, or
        `alpaca.first_span_lead` off (no `first_sessions` at all, #1122:
        the resolver, not a raw listing row, decides which row the first
        span is -- an unreadable ticker (#844) or a same-day typo dropped
        (#819) can move it)."""
        return self._first_lead_of.get(security_id)


def _company(security_id: str) -> str:
    """The CIK of a `<cik>` or `<cik>:<class>` id; any other id is its own."""
    head, sep, _ = security_id.partition(":")
    return head if sep and head.isdigit() else security_id


#: A repair successor's id (#820, `store.master`): `<cik>@<valid_from>`,
#: with `-<n>` when that id was taken.
_SUCCESSOR_ID = re.compile(r"(\d+)@(\d{4}-\d{2}-\d{2})(?:-(\d+))?")


def repair_successor_cuts(
    listings: Iterable[Mapping[str, Any]],
) -> dict[str, tuple[date, str]]:
    """`_successor_cuts`, for readers outside the resolver (#4155): per old id,
    its earliest repair successor's first listing day and id. Pure."""
    return _successor_cuts(listings)


def _successor_cuts(listings: Iterable[Mapping[str, Any]]) -> dict[str, tuple[date, str]]:
    """Per old id, the first listing day and id of its earliest repair successor
    (`<cik>@<date>`, #3056) that covers it (#3474): an id of the successor's
    issuer (`_issuer`) whose first listing row is earlier than the
    successor's and that shares one of its class titles (`store.master`'s
    normalised title), exactly the pairs `health`'s
    `old_id_bars_after_successor` reads (a preferred's id is never cut by the
    common's successor; on one day, the smallest id). Pure."""
    first: dict[str, date] = {}
    titles: dict[str, set[str]] = defaultdict(set)
    for row in listings:
        sid = str(row["security_id"])
        day = row["valid_from"]
        if sid not in first or day < first[sid]:
            first[sid] = day
        title = row.get("class_title")
        if title and (norm := _norm_title(str(title))):
            titles[sid].add(norm)
    by_issuer: dict[str, list[str]] = defaultdict(list)
    for sid in first:
        by_issuer[_issuer(sid)].append(sid)
    out: dict[str, tuple[date, str]] = {}
    for successor, start in sorted(first.items()):
        if _SUCCESSOR_ID.fullmatch(successor) is None:
            continue
        for old in by_issuer[_issuer(successor)]:
            if old != successor and first[old] < start and titles[old] & titles[successor]:
                out[old] = min(out.get(old, (start, successor)), (start, successor))
    return out


def _succeeds(successor: str, security_id: str) -> bool:
    """True when `successor` is a repair successor id of `security_id`'s
    company (#874): `<cik>@<date>` for `<cik>`, `<cik>:<class>`, or an
    older successor `<cik>@<earlier date>` (a second relisting; on one
    date, the `-<n>` id made later)."""
    match = _SUCCESSOR_ID.fullmatch(successor)
    if match is None or successor == security_id:
        return False
    older = _SUCCESSOR_ID.fullmatch(security_id)
    if older is None:
        return _company(security_id) == match[1]
    mine = (match[2], int(match[3] or 1))
    return older[1] == match[1] and (older[2], int(older[3] or 1)) < mine


def _lead_floor(
    security_id: str,
    first_sessions: Mapping[str, date],
    company_first: Mapping[str, date],
    equity_of: Mapping[str, int],
    equity_ids: Collection[str],
) -> date | None:
    """The first session a first-span lead (#974) may reach back to: the
    security's own, or, for a class id (`<cik>:<class>`) that is its
    company's only equity id (`equity_of`: ids with an equity span per
    `_issuer`), the earlier of its own and its company's (`company_first`,
    #3080). A class id's own `securities` row starts at the first cover page
    naming its class (iXBRL cover tagging, 2019 to 2021 by filer size), so
    its own first session is its first span's start and the lead's window
    was empty (BLNK's common from 2021-08-13, its company filing from
    2008). Any other equity id of the same issuer (the bare id under an
    earlier ticker, a sibling class, a repair successor) keeps the own
    floor: leading there could copy that id's history onto a second id.
    `first_sessions` holds only rows known at the run, so the company's
    floor is never later knowledge."""
    own = first_sessions.get(security_id)
    company = _company(security_id)
    if own is None or company == security_id or company not in company_first:
        return own  # no own row known at the run: no lead, as before #3080
    if security_id not in equity_ids or equity_of.get(_issuer(security_id), 0) != 1:
        return own  # not equity itself, or another equity id of the issuer
    return min(own, company_first[company])


def _issuer(security_id: str) -> str:
    """The CIK every id of one issuer shares (`_same_issuer`): `<cik>`,
    `<cik>:<class>` and a repair successor `<cik>@<date>`; any other id is
    its own."""
    match = _SUCCESSOR_ID.fullmatch(security_id)
    return match[1] if match is not None else _company(security_id)


def _same_issuer(one: str, other: str) -> bool:
    """True for two ids of one company (rule 8, #1314): one CIK (`<cik>`,
    `<cik>:<class>`), or a repair successor (`<cik>@<date>`, #820) of the
    other's company."""
    return _company(one) == _company(other) or _succeeds(one, other) or _succeeds(other, one)


def _covers_a_session(span: TickerSpan, start: date, end: date) -> bool:
    """True when `span` covers an XNYS session in `[start, end)`."""
    first = max(span.start, start)
    last = end if span.end is None else min(span.end, end)
    if first >= last:
        return False
    return (first if is_session(first) else next_session(first)) < last


def _holds_before(holder: TickerSpan, span: TickerSpan) -> bool:
    """True if `holder`, another class of `span`'s company, already held the
    ticker when `span` started: `span` never holds it (a later class of one
    company never takes over its ticker, not even once `holder` ends)."""
    return (
        holder.security_id != span.security_id
        and _company(holder.security_id) == _company(span.security_id)
        and holder.start < span.start
        and holder.covers(span.start)
    )


def _same_day_pair(rows: Sequence[_Row]) -> date | None:
    """The first day a security's sorted rows list two different tickers on
    equity rows (placeholder and non-equity rows aside), or `None`."""
    for row, following in itertools.pairwise(r for r in rows if r.kind == EQUITY):
        if row.day == following.day and row.ticker != following.ticker:
            return row.day
    return None


def is_same_day_typo(held: str | None, tickers: Collection[str]) -> bool:
    """True when `held` (a security's ticker just before a same-day,
    two-ticker listing day) is one of `tickers` (the tickers tied that
    day): the pair is a cover page's typo (#819; spec req 11 amendment
    #822 part 2), and the security keeps `held`, never a genuine
    same-start listing. Shared with `health._overlapping_listings`
    (#846), so the two rules can never drift apart."""
    return held is not None and held in tickers


_INTERNAL_WHITESPACE = re.compile(r"\s+")


def same_alpaca_symbol(one: str, other: str) -> bool:
    """True when `one` and `other` are the one Alpaca symbol under two
    filer spellings (#846): `alpaca_symbol` already folds a `-` or `/`
    one-letter class suffix into `.` (`CRD-A`, `CRD.A`); a run of spaces
    before such a suffix is the same filer slip (`MOTV U`, `MOTV.U`) and
    is folded the same way here, for comparison only -- `alpaca_symbol`
    itself, and what it sends Alpaca, is unchanged."""

    def folded(ticker: str) -> str | None:
        return alpaca_symbol(_INTERNAL_WHITESPACE.sub("-", _strip_footnote(ticker)))

    left, right = folded(one), folded(other)
    return left is not None and left == right


def _unreadable(row: _Row) -> bool:
    """An equity row whose ticker is no symbol even after `alpaca_symbol`'s
    folds (an exchange name, `F&G`, a digit): a cover page's slip (#844)."""
    return row.kind == EQUITY and alpaca_symbol(row.ticker) is None


def _row_order(row: _Row) -> tuple[date, bool, str]:
    """A placeholder or non-equity row sorts first on its day, so it never
    ends the span of an equity ticker listed that same day."""
    return row.day, row.kind == EQUITY, row.ticker


def _clean_rows(rows: Sequence[_Row]) -> tuple[list[_Row], date | None, int, int]:
    """A security's sorted rows less each same-day typo (#819) and with
    each unreadable equity row (#844) ignored; the first same-day pair day
    left, or `None`; and how many typo and unreadable rows there were.

    An unreadable row never ends the security's span: on a day that also
    lists a readable equity ticker it is dropped, and otherwise it is read
    as the ticker of the security's last row before that day, once that
    day's typos are dropped, when that row is a readable equity row
    (Vulcan's 10-Qs naming `New York Stock Exchange` for `VMC`). With no
    such row (its first row, or after a placeholder or non-equity row) it
    is kept as written, a span that holds a ticker Alpaca is never sent,
    as before. The typo rule runs on the readable rows first, so a typo's
    ticker is never carried on."""
    readable = [r for r in rows if not _unreadable(r)]
    out, pair_day = _drop_same_day_typos(readable)
    typos = len(readable) - len(out)
    ignored = 0
    for row in (r for r in rows if _unreadable(r)):
        if any(r.day == row.day and r.kind == EQUITY for r in readable):
            ignored += 1
            continue
        before = [r for r in out if r.day < row.day]
        if before and before[-1].kind == EQUITY and not _unreadable(before[-1]):
            row = replace(row, ticker=before[-1].ticker, written=row.ticker)
            ignored += 1
        out.append(row)
        out.sort(key=_row_order)
    return out, pair_day, typos, ignored


def _later_filing(rows: list[_Row], day: date) -> list[_Row] | None:
    """`rows` less the equity rows of `day` filed before the day's latest
    filing (#3291), or `None` when that leaves the pair standing: a row
    with no stamp, two tickers filed at the latest moment, or no next equity
    row under the later filing's ticker (nothing confirms it), shows nothing."""
    today = [r for r in rows if r.day == day and r.kind == EQUITY]
    stamps = [r.known_at for r in today]
    if any(stamp is None for stamp in stamps):
        return None
    latest = max(s for s in stamps if s is not None)
    if len({r.ticker for r in today if r.known_at == latest}) > 1:
        return None
    winner = next(r.ticker for r in today if r.known_at == latest)
    after = next((r for r in rows if r.day > day and r.kind == EQUITY), None)
    if after is None or after.ticker != winner:
        return None  # the later filing may itself be a slip: nothing confirms it
    return [r for r in rows if not (r in today and r.known_at != latest)]


def _drop_same_day_typos(rows: Sequence[_Row]) -> tuple[list[_Row], date | None]:
    """A security's sorted rows less each same-day typo (#819), and the
    first same-day pair day left, or `None`.

    On a day whose equity rows list two tickers, one of them the ticker of
    the security's row just before that day (an equity row), the others
    are a cover page's slip (FutureFuel naming Ford's `F` beside its own
    `FF`): their rows are dropped and the security keeps its ticker. A pair
    with no such ticker is decided by the later filing when the rows carry
    different `known_at` stamps (#3291: Aeva's IPV at 06:33, AEVA at 17:01
    of 2021-06-02); otherwise it stays a pair."""
    kept = list(rows)
    while (day := _same_day_pair(kept)) is not None:
        before = [r for r in kept if r.day < day]
        held = before[-1].ticker if before and before[-1].kind == EQUITY else None
        tickers = {r.ticker for r in kept if r.day == day and r.kind == EQUITY}
        if not is_same_day_typo(held, tickers):
            later = _later_filing(kept, day)
            if later is None:
                return kept, day
            kept = later
            continue
        kept = [r for r in kept if not (r.day == day and r.kind == EQUITY and r.ticker != held)]
    return kept, None


def _carry_orphan_changes(
    listings: Sequence[Mapping[str, Any]],
    changes: Sequence[tuple[str, date, str, str]],
    class_symbols: Mapping[str, str] | None,
) -> list[tuple[str, date, str, str]]:
    """`changes` `(security_id, process_date, old, new)` with each one whose
    security has no row in `listings` re-keyed to the one id of the same
    issuer (`_same_issuer`) whose last equity row before `process_date` is
    under `old` (#3466); a change with no such id, or several, is kept as it
    is. Pure: the listings are those known at the run."""
    by_security: dict[str, list[tuple[date, str]]] = defaultdict(list)
    for row in listings:
        ticker = str(row["ticker"])
        if is_placeholder_ticker(ticker) or listing_kind(ticker, row.get("class_title")) != EQUITY:
            continue
        symbol = master_symbol(row, class_symbols) or ticker
        by_security[str(row["security_id"])].append((row["valid_from"], symbol))
    known = {str(row["security_id"]) for row in listings}
    out: list[tuple[str, date, str, str]] = []
    for security_id, day, old, new in changes:
        if security_id not in known:
            heirs = [
                sid
                for sid, rows in by_security.items()
                if _same_issuer(sid, security_id) and _last_under(rows, day, old)
            ]
            if len(heirs) == 1:
                security_id = heirs[0]
        out.append((security_id, day, old, new))
    return out


def _equity_rows_under(
    listings: Sequence[Mapping[str, Any]],
    symbol: str,
    class_symbols: Mapping[str, str] | None,
) -> Iterator[tuple[str, date]]:
    """`(security_id, valid_from)` of each equity row in `listings` under
    `symbol` (Alpaca's form)."""
    for row in listings:
        ticker = str(row["ticker"])
        if is_placeholder_ticker(ticker) or listing_kind(ticker, row.get("class_title")) != EQUITY:
            continue
        if same_alpaca_symbol(master_symbol(row, class_symbols) or ticker, symbol):
            yield str(row["security_id"]), row["valid_from"]


def _drop_sibling_renames(
    listings: Sequence[Mapping[str, Any]],
    changes: Sequence[tuple[str, date, str, str]],
    class_symbols: Mapping[str, str] | None,
) -> tuple[list[Mapping[str, Any]], int]:
    """`listings` without each `snapshot` row that only restates a stored
    symbol change of its security into a ticker another id of its issuer
    lists from a later day (#4120), and how many were dropped.

    `store.master.derive_rename_listings` (#3057) writes a change's new
    ticker as a `snapshot` row on the changed security from the change's
    session, open-ended. When the change was SPAC-era (the bare id's
    `DCRC -> SLDP` of 2021-12-09) and the company's common later got its
    own class id listing the ticker from its first cover page (`:common-stock`
    from 2022-03-23), that row makes the bare id the earlier holder, so the
    later-class rule (`_holds_before`) took every session of the ticker from
    the class id: one company-class priced under two ids. Without the row
    the change is followed and refused for the sibling, and #3471's window
    gives the bare id the ticker only up to the sibling's first row, as the
    resolver did before the row was written. A row is dropped only when
    its security has a stored change into its ticker (same Alpaca symbol)
    whose session it starts on (`process_date`, or the next session), and
    the sibling's first row under the ticker (`_sibling_start`) is later
    than the row. Pure: the listings and changes are those known at the run."""
    starts: dict[str, list[tuple[date, str]]] = defaultdict(list)
    for security_id, day, _old, new in changes:
        session = day if is_session(day) else next_session(day)
        starts[security_id].append((session, new))
    out: list[Mapping[str, Any]] = []
    dropped = 0
    for row in listings:
        security_id = str(row["security_id"])
        ticker = str(row["ticker"])
        if row.get("provenance") == _SNAPSHOT and any(
            row["valid_from"] == session and same_alpaca_symbol(ticker, new)
            for session, new in starts.get(security_id, ())
        ):
            sibling = _sibling_start(listings, security_id, ticker, class_symbols)
            if sibling is not None and sibling > row["valid_from"]:
                dropped += 1
                continue
        out.append(row)
    return out, dropped


def _sibling_start(
    listings: Sequence[Mapping[str, Any]],
    security_id: str,
    symbol: str,
    class_symbols: Mapping[str, str] | None,
) -> date | None:
    """The first `valid_from` of an equity row under `symbol` in `listings`
    of another id of `security_id`'s issuer (`_same_issuer`), else `None`
    (#3471: AlTi's Class A id listing `ALTI` from 2023-04-17 when the bare
    id's `GLBL -> ALTI` is refused). Pure."""
    return min(
        (
            day
            for sid, day in _equity_rows_under(listings, symbol, class_symbols)
            if sid != security_id and _same_issuer(sid, security_id)
        ),
        default=None,
    )


def _window_takes(base: ListingResolver, end: tuple[str, date, str, str, date | None]) -> bool:
    """True when the #3471 window of `end` (`security_id`, day, old, new,
    until) covers a session, before the run's day, that `base` (the listings
    alone) gives the new ticker to another security."""
    security_id, day, _, new, until = end
    if until is None:
        return False
    symbol = alpaca_symbol(new) or new
    last = min(until - timedelta(days=1), base.run_day)
    for session in _sessions_through(day, last):
        owner = base.resolve(symbol, session) or base.lead(symbol, session)
        if owner not in (None, security_id):
            return True
    return False


def _last_under(rows: Sequence[tuple[date, str]], day: date, symbol: str) -> bool:
    """True when the latest of `rows` `(valid_from, ticker)` before `day`
    names `symbol` (one of them, on a day with two)."""
    before = [d for d, _ in rows if d < day]
    if not before:
        return False
    last = max(before)
    return any(d == last and same_alpaca_symbol(t, symbol) for d, t in rows)


def _follow_changes(
    rows: Sequence[_Row], changes: Iterable[tuple[date, str, str]]
) -> tuple[list[_Row], list[tuple[date, str, str]], int]:
    """A security's cleaned rows with each stored symbol change
    `(process_date, old, new)` (#1696) followed where its listing rows lag
    it, the changes followed, and how many matched no listing.

    A change is followed when the security's last equity row before
    `process_date` is under `old` and no equity row of that day already
    names `new`: a row under `new` (Alpaca's symbol) is added on
    `process_date`, so the span under `old` ends there and the span under
    `new` starts there (a later cover page under `new` joins that span),
    and the rows under `old` from that day up to the security's next equity
    row under another ticker are dropped as lagging cover pages. A change whose
    symbols are one Alpaca symbol (a CUSIP change) bounds nothing; one the
    listings already show (the last equity row before the day, or one that
    day, under `new`) needs nothing; any other matches no listing and is
    counted, never followed."""
    out = list(rows)
    followed: list[tuple[date, str, str]] = []
    unmatched = 0
    for day, old, new in sorted(changes):
        if same_alpaca_symbol(old, new):
            continue
        today = [r for r in out if r.day == day and r.kind == EQUITY]
        if any(same_alpaca_symbol(r.ticker, new) for r in today):
            continue
        before = [r for r in out if r.day < day and r.kind == EQUITY]
        last = before[-1] if before else None
        if last is not None and last.kind == EQUITY and same_alpaca_symbol(last.ticker, new):
            continue
        if last is None or last.kind != EQUITY or not same_alpaca_symbol(last.ticker, old):
            unmatched += 1
            continue
        stop = next(
            (
                r.day
                for r in out
                if r.day > day and r.kind == EQUITY and not same_alpaca_symbol(r.ticker, old)
            ),
            None,
        )
        lagging = [
            r
            for r in out
            if r.day >= day and (stop is None or r.day < stop) and same_alpaca_symbol(r.ticker, old)
        ]
        out = [r for r in out if r not in lagging]
        out.append(_Row(day, alpaca_symbol(new) or new, EQUITY))
        out.sort(key=_row_order)
        followed.append((day, old, new))
    return out, followed, unmatched


# --- bars ------------------------------------------------------------------


def feed_source(payload: Mapping[str, Any]) -> str:
    """`alpaca_<feed>` for a bars payload, or `ValueError` if the payload
    names no known feed."""
    feed = payload.get("feed")
    if feed not in _FEEDS:
        raise ValueError(f"bars payload names no known feed: {feed!r}")
    return f"alpaca_{feed}"


def _session_of(stamp: str) -> date:
    instant = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError(f"bar timestamp {stamp!r} has no zone")
    session = instant.astimezone(_NEW_YORK).date()
    if not is_session(session):
        raise ValueError(f"bar timestamp {stamp!r} is not on an XNYS session")
    return session


def _is_int_zero(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == 0


def _require_unique(keys: Sequence[tuple[Any, ...]], what: str) -> None:
    for key, following in itertools.pairwise(keys):
        if key == following:
            raise ValueError(f"payload repeats the {what} {key}")


def _rate(row: Mapping[str, Any], field: str, *, positive: bool) -> float:
    """A real, finite rate from `row` (not a bool or string); split rates
    must be positive, a dividend non-negative."""
    value = row[field]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{field} must be a number, got {value!r}")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{field} must be finite, got {value!r}")
    if number < 0 or (positive and number == 0):
        raise ValueError(
            f"{field} must be {'positive' if positive else 'non-negative'}, got {value!r}"
        )
    return number


@dataclass(frozen=True)
class BarsParse:
    bars: tuple[Bar, ...]
    unresolved: tuple[tuple[str, date], ...]  # (symbol, session)
    placeholders: tuple[tuple[str, date], ...]  # (security_id, session)


def _bar(
    symbol: str, session: date, row: Mapping[str, Any], security_id: str, source: str
) -> Bar | None:
    """The `Bar` of one payload row, or `None` for a zero-volume placeholder."""
    trades = row["n"]
    if isinstance(trades, bool) or not isinstance(trades, int) or trades < 0:
        raise ValueError(f"{symbol} {session}: trade count must be an int, got {trades!r}")
    if _is_int_zero(row["v"]) and trades == 0:
        return None
    return Bar(
        security_id=security_id,
        session=session,
        open=row["o"],
        high=row["h"],
        low=row["l"],
        close=row["c"],
        volume=row["v"],
        known_at=bar_known_at(session),
        source=source,
    )


@_fail_closed
def parse_bars(
    payload: Mapping[str, Any], resolve: Resolve, lead: Resolve | None = None
) -> BarsParse:
    """`Bar`s from an `alpaca_raw.daily_bars` payload, each resolved with
    `resolve(symbol, session)` and known at its session's close.

    With `lead` (`ListingResolver.lead`, #843), a row `resolve` leaves out
    goes to `lead(symbol, session)` when that security has no row (a bar
    or a zero-volume placeholder) that session from the rest of the
    payload (a renamed company's new symbol on the sessions after its old
    symbol's last bar); otherwise it stays unresolved."""
    source = feed_source(payload)
    bars: list[Bar] = []
    unresolved: list[tuple[str, date]] = []
    placeholders: list[tuple[str, date]] = []
    pending: list[tuple[str, date, Mapping[str, Any]]] = []
    for symbol, rows in payload["bars"].items():
        for row in rows:
            session = _session_of(row["t"])
            security_id = resolve(symbol, session)
            if security_id is None:
                pending.append((symbol, session, row))
                continue
            bar = _bar(symbol, session, row, security_id, source)
            if bar is None:
                placeholders.append((security_id, session))
            else:
                bars.append(bar)
    have = {bar.key for bar in bars} | set(placeholders)  # any own row stops the lead
    for symbol, session, row in pending:
        security_id = lead(symbol, session) if lead is not None else None
        if security_id is None or (security_id, session) in have:
            unresolved.append((symbol, session))
            continue
        key = (security_id, session)
        bar = _bar(symbol, session, row, security_id, source)
        have.add(key)
        if bar is None:
            placeholders.append(key)
        else:
            bars.append(bar)
    bars.sort(key=lambda b: (b.security_id, b.session))
    _require_unique([b.key for b in bars], "bar")
    return BarsParse(tuple(bars), tuple(unresolved), tuple(placeholders))


# --- corporate actions ---------------------------------------------------------


@dataclass(frozen=True)
class ActionsParse:
    actions: tuple[CorporateAction, ...]
    unresolved: tuple[tuple[str, date], ...]  # (symbol, ex_date)
    unsupported: tuple[str, ...]  # categories present but not stored
    symbol_changes: tuple[SymbolChange, ...] = ()
    self_spinoff: int = 0
    symbol_change_reused: int = 0
    symbol_change_conflict: int = 0
    reused_symbols: tuple[str, ...] = ()
    stock_ratio_cash: int = 0
    stock_rows_unusable: int = 0
    stock_dividends_stored: int = 0
    stock_rows_refused: tuple[str, ...] = ()  # "SYMBOL ex-date rate (why)"
    #: #1506: the daily request's `spin_offs` or `name_changes` category when
    #: it was malformed and left out (`AlpacaPriceSource.corporate_actions`,
    #: `.symbol_changes`), so it never fails the day's other rows.
    malformed_categories: tuple[str, ...] = ()
    #: #1676: a category whose request got no answer (a transport error); the
    #: next daily run's window still covers its days, so it is asked again.
    unanswered_categories: tuple[str, ...] = ()
    #: #1673: spin-off records returned as revisions of an earlier
    #: distribution of the same (child, parent) in the same payload (spec
    #: "Spin-offs"); identities left out because two differing rows share one
    #: process date (no order, named as "SYMBOL->SYMBOL process_date"); and
    #: spin-offs whose parent and child were both not in the request
    #: (`AlpacaPriceSource.corporate_actions`), dropped.
    spinoff_revisions: int = 0
    spinoff_unordered: tuple[str, ...] = ()
    spinoffs_unrequested: int = 0
    #: #1762 (spec "Mergers"): the records read from `cash_mergers`,
    #: `stock_mergers` and `stock_and_cash_mergers`; the rows refused, each
    #: named "id kind SYMBOL: why" (a bad row never fails the payload); two
    #: ids for one acquiree and one effective date, both returned and named
    #: "SYMBOL effective_date"; acquirers that resolve to the acquiree,
    #: counted and not stored; identities left out because two differing
    #: rows share one stamp, named "SYMBOL id".
    mergers: tuple[Merger, ...] = ()
    merger_rows_refused: tuple[str, ...] = ()
    merger_conflict: tuple[str, ...] = ()
    merger_self: int = 0
    merger_unordered: tuple[str, ...] = ()
    #: #2957: dividends on the reviewed-duplicate list (`store.dividend_reviews`,
    #: the id `repair.retract_dividends` deleted), refused so a backfill never
    #: re-inserts them; counted on the run message.
    reviewed_duplicates_refused: int = 0
    #: #3054: name changes whose old symbol the master never lists, stored
    #: under the security holding the new symbol the session before the change
    #: (the master back-dates the new ticker).
    symbol_change_backdated: int = 0
    #: #3054: splits and dividends kept under a pre-rename symbol
    #: (`ListingResolver.action_alias`), each "SECURITY type ex-date under SYMBOL".
    aliased: tuple[str, ...] = ()
    #: #3058: `(parent security, ex_date)` of every `spin_offs` row read whose
    #: parent resolved, its child resolved or not: the days a split row of
    #: that parent is the spin-off's echo, not a split.
    spinoff_parents: tuple[tuple[str, date], ...] = ()
    #: #3058: split rows refused as the echo of their security's spin-off on
    #: the same ex-date (`AlpacaPriceSource.corporate_actions`), each named
    #: "security_id ex_date ratio" on the run message for review: a real split
    #: refused this way leaves an unexplained price jump (`price_jumps`), never
    #: a silent one.
    spinoff_echo_splits_refused: tuple[str, ...] = ()
    #: #3058: split rows on the reviewed spin-off list (`store.spinoff_splits`,
    #: the identity `repair.retract_spinoff_splits` deleted), refused so a
    #: backfill never re-inserts them.
    reviewed_spinoff_splits_refused: int = 0
    #: #3392: reviewed spin-offs (`store.reviewed_spinoffs`) returned because
    #: the feed had no action for their (child, parent) identity.
    reviewed_spinoffs_added: int = 0


#: Alpaca's merger categories and the `Merger.kind` of each (spec "Mergers").
_MERGER_CATEGORIES = {
    "cash_mergers": "cash",
    "stock_mergers": "stock",
    "stock_and_cash_mergers": "stock_and_cash",
}
#: The rate fields each kind must carry, and the ones it must not.
_MERGER_RATES = {
    "cash": ({"rate"}, {"acquirer_rate", "acquiree_rate", "cash_rate"}),
    "stock": ({"acquirer_rate", "acquiree_rate"}, {"rate", "cash_rate"}),
    "stock_and_cash": ({"acquirer_rate", "acquiree_rate", "cash_rate"}, {"rate"}),
}


class _MergerRefused(Exception):
    """One merger row cannot be stored; the message says why."""


def _merger_text(row: Mapping[str, Any], field: str, *, required: bool) -> str:
    value = row.get(field)
    if value is None or value == "":
        if required:
            raise _MergerRefused(f"no {field}")
        return ""
    if not isinstance(value, str):
        raise _MergerRefused(f"{field} is not text")
    return value


def _merger_date(row: Mapping[str, Any], field: str) -> date:
    value = row.get(field)
    try:
        if not isinstance(value, str):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise _MergerRefused(f"{field} missing or unparsable") from None


def _merger_rate(row: Mapping[str, Any], field: str) -> float:
    value = row[field]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _MergerRefused(f"{field} is not a positive finite number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise _MergerRefused(f"{field} is not a positive finite number")
    return number


def _parse_mergers(
    payload: Mapping[str, Any],
    holder: Resolve,
    *,
    process_start: date | None,
    process_end: date | None,
) -> dict[str, Any]:
    """`Merger` records from the three merger categories (spec "Mergers",
    parsing). The acquiree resolves on the last session before the effective
    date, the acquirer on the first session on or after it, both through
    `holder`. Rows are kept by `process_date` in `[process_start,
    process_end]`, whatever the effective date, and stamped by
    `announcement_date_known_at(process_date)`. A bad row is named in
    `refused` and the others are kept; an unresolved acquiree (or the
    acquirer of a stock kind) is reported, not returned."""
    refused: list[str] = []
    unresolved: list[tuple[str, date]] = []
    merger_self = 0
    # (acquiree, Alpaca id) -> known_at -> record: a repeat is one record,
    # differing rows are revisions in stamp order; a stamp with two
    # differing rows has no order, so the identity is left out (#1673 rule).
    records: dict[tuple[str, str], dict[datetime, Merger]] = defaultdict(dict)
    unordered: dict[tuple[str, str], str] = {}
    for category, kind in _MERGER_CATEGORIES.items():
        rows = payload.get(category, [])
        if not isinstance(rows, list):
            raise ValueError(f"category {category!r} is not a list")
        for row in rows:
            name = f"{category} row"
            if isinstance(row, Mapping):
                name = f"{row.get('id') or 'no id'} {kind} {row.get('acquiree_symbol') or '?'}"
            try:
                if not isinstance(row, Mapping):
                    raise _MergerRefused("row is not an object")
                process_date = _merger_date(row, "process_date")
                if (process_start is not None and process_date < process_start) or (
                    process_end is not None and process_date > process_end
                ):
                    continue
                action_id = row.get("id")
                if not isinstance(action_id, str) or not action_id:
                    raise _MergerRefused("no id")
                effective_date = _merger_date(row, "effective_date")
                payable_date = None
                if row.get("payable_date") not in (None, ""):
                    payable_date = _merger_date(row, "payable_date")
                wanted, forbidden = _MERGER_RATES[kind]
                present = {f for f in wanted | forbidden if row.get(f) is not None}
                if present != wanted:
                    raise _MergerRefused("rates do not match the kind")
                rates = {f: _merger_rate(row, f) for f in sorted(wanted)}
                acquiree_symbol = _merger_text(row, "acquiree_symbol", required=True)
                acquirer_symbol = _merger_text(row, "acquirer_symbol", required=False)
                acquiree_cusip = _merger_text(row, "acquiree_cusip", required=False)
                acquirer_cusip = _merger_text(row, "acquirer_cusip", required=False)
                if kind != "cash" and not acquirer_symbol:
                    raise _MergerRefused("a stock kind with an empty acquirer_symbol")
                if kind == "stock_and_cash" and rates["acquiree_rate"] != 1:
                    raise _MergerRefused("a stock_and_cash row with acquiree_rate != 1")
                if acquirer_symbol and acquirer_symbol == acquiree_symbol:
                    raise _MergerRefused(
                        f"acquirer_symbol equals acquiree_symbol "
                        f"(acquiree cusip {acquiree_cusip!r}, acquirer cusip {acquirer_cusip!r})"
                    )
                known_at = announcement_date_known_at(process_date)
                acquiree = holder(acquiree_symbol, previous_session(effective_date))
                acquirer_day = (
                    effective_date if is_session(effective_date) else next_session(effective_date)
                )
                acquirer = holder(acquirer_symbol, acquirer_day) if acquirer_symbol else None
            except _MergerRefused as why:
                refused.append(f"{name}: {why}")
                continue
            except DateOutOfBounds:
                refused.append(f"{name}: a date outside the calendar")
                continue
            if acquiree is None:
                unresolved.append((acquiree_symbol, effective_date))
            if acquirer is None and kind != "cash":
                unresolved.append((acquirer_symbol, effective_date))
            if acquiree is None or (acquirer is None and kind != "cash"):
                continue
            if acquirer == acquiree:
                merger_self += 1
                continue
            if kind == "cash":
                share_ratio, cash = None, rates["rate"]
            elif kind == "stock":
                share_ratio, cash = rates["acquirer_rate"] / rates["acquiree_rate"], None
            else:
                share_ratio, cash = rates["acquirer_rate"], rates["cash_rate"]
            merger = Merger(
                security_id=acquiree,
                kind=kind,
                acquirer_security_id=acquirer,
                acquiree_symbol=acquiree_symbol,
                acquiree_cusip=acquiree_cusip,
                acquirer_symbol=acquirer_symbol,
                acquirer_cusip=acquirer_cusip,
                share_ratio=share_ratio,
                cash_per_share=cash,
                effective_date=effective_date,
                process_date=process_date,
                payable_date=payable_date,
                known_at=known_at,
                source=_ACTIONS_SOURCE,
                source_action_id=action_id,
            )
            held = records[merger.key].setdefault(known_at, merger)
            if not held.same_values(merger):
                unordered[merger.key] = f"{acquiree_symbol} {action_id}"
    mergers = [
        records[identity][stamp]
        for identity in sorted(records)
        if identity not in unordered
        for stamp in sorted(records[identity])
    ]
    deals: dict[tuple[str, date], set[str]] = defaultdict(set)
    symbols: dict[tuple[str, date], str] = {}
    for m in mergers:
        deals[(m.security_id, m.effective_date)].add(m.source_action_id)
        symbols[(m.security_id, m.effective_date)] = m.acquiree_symbol
    conflict = sorted(f"{symbols[d]} {d[1]}" for d, ids in deals.items() if len(ids) > 1)
    mergers.sort(key=lambda m: (m.security_id, m.effective_date, m.source_action_id, m.known_at))
    return {
        "mergers": tuple(mergers),
        "refused": tuple(refused),
        "unresolved": tuple(unresolved),
        "self": merger_self,
        "conflict": tuple(conflict),
        "unordered": tuple(sorted(unordered.values())),
    }


@_fail_closed
def parse_corporate_actions(
    payload: Mapping[str, Any],
    resolve: Resolve,
    lead: Resolve | None = None,
    *,
    process_start: date | None = None,
    process_end: date | None = None,
    lag_days: int = 90,
    stock_rules: AlpacaConfig | None = None,
    backdated: Callable[[str, str, date], bool] | None = None,
) -> ActionsParse:
    """Splits, dividends, spin-offs and name changes from an actions
    payload, on the first-seen proxy, resolved on the last session before
    each ex-date. Alpaca's stable `id` becomes `source_action_id`, so a
    re-dated action is a revision of one event (#108, #181); a row without
    one has none.

    With `lead` (`ListingResolver.lead` with `actions=True`, #974), a row
    `resolve` leaves out goes to `lead(symbol, session)` on that same
    session (a split under a first span's ticker before its first cover
    page); otherwise it stays unresolved.

    A `stock_dividends` row is a `split` of its `rate` (#1618), stored
    only when it has an id no other row uses, `1 < rate <
    stock_dividend_max_rate`, and its security has no split within
    `stock_dividend_split_sessions` of its ex-date (`stock_rules`,
    default `AlpacaConfig()`); any other is refused and named in
    `stock_rows_refused`, never an error for the payload. A same-date
    cash row repeating a stock rate (exactly, #1617, or within
    `stock_dividend_echo_tolerance` with `1 < amount < max`) is skipped
    and counted in `stock_ratio_cash`.

    A `name_changes` row whose old symbol resolves to no one in the lag
    window is stored under the new symbol's holder on the session before the
    change only with `backdated` (`ListingResolver.backdated`, #3054) true
    for that holder, symbol and session (the master dates today's ticker
    back and never lists the old one); counted in `symbol_change_backdated`.
    Without `backdated` such a row stays unresolved.

    A `spin_offs` row's child is resolved under `regular_way_symbol(new_symbol)`
    on its ex-date, so a when-issued `MSGR.WI` is the master's `MSGR` (#2112);
    with no such listing that session it is unresolved under Alpaca's symbol.
    The resolved parent and ex-date of every `spin_offs` row read, its child
    resolved or not, are returned in `spinoff_parents` (#3058).

    Several `spin_offs` rows of one identity (child, parent) are revisions
    of one record (#1673; spec "Spin-offs": a second distribution from the
    same parent to the same child is a revision of the first). Each distinct
    row is returned at its own stamp, oldest first, so the writer's revision
    rule (`ingest._add_actions`: the latest record known at the run) picks
    the value, and a later row not yet knowable never hides an earlier one
    that is; the extra records are counted in `spinoff_revisions`. An
    identical repeat is one record. Two differing rows with the same
    `process_date` (one stamp) have no order: that identity is left out
    and named in `spinoff_unordered`, whatever the row order, and the
    payload's other rows are kept."""
    rules = stock_rules if stock_rules is not None else AlpacaConfig()
    actions: list[CorporateAction] = []
    unresolved: list[tuple[str, date]] = []
    unsupported: list[str] = []
    symbol_changes: list[SymbolChange] = []
    self_spinoff = reused = conflict = backdated_changes = 0
    # (child, parent) -> known_at -> record: each distinct distribution of a
    # spin-off identity (#1673); a stamp with two differing rows is unordered.
    spins: dict[tuple[str, str], dict[datetime, CorporateAction]] = defaultdict(dict)
    spin_parents: set[tuple[str, date]] = set()  # #3058: (parent, ex_date)
    unordered: dict[tuple[str, str], str] = {}
    reused_symbols: list[str] = []

    def holder(symbol: str, day: date) -> str | None:
        result = resolve(symbol, day)
        return result if result is not None else lead(symbol, day) if lead is not None else None

    merged = _parse_mergers(payload, holder, process_start=process_start, process_end=process_end)
    unresolved.extend(merged["unresolved"])

    # Split ex-dates by resolved security and by symbol, so a split paid as
    # a stock dividend (listed in both categories) is adjusted once (#1618).
    # A malformed split row is left to the main loop, which raises for it.
    split_days: dict[tuple[str, str], set[date]] = defaultdict(set)
    for category in sorted(_SPLIT_CATEGORIES):
        split_rows = payload.get(category)
        if not isinstance(split_rows, list):
            continue
        for row in split_rows:
            try:
                split_day = date.fromisoformat(row["ex_date"])
                split_days[("symbol", row["symbol"])].add(split_day)
                split_holder = holder(row["symbol"], previous_session(split_day))
            except (KeyError, TypeError, ValueError, DateOutOfBounds):
                continue
            if split_holder is not None:
                split_days[("security", split_holder)].add(split_day)

    # Alpaca sometimes repeats a stock-dividend ratio in cash_dividends.
    # Only a complete, resolved stock row is evidence to suppress cash.
    # A stock dividend is a share-ratio adjustment, just like a split.
    stock_rates: dict[tuple[str, date], set[float]] = defaultdict(set)
    stock_rows_unusable = 0
    stock_dividends_stored = 0
    stock_candidates: list[tuple[CorporateAction, str]] = []
    stock_refused: list[str] = []
    stock_rows = payload.get("stock_dividends", [])
    if isinstance(stock_rows, list):
        for stock in stock_rows:
            if not isinstance(stock, Mapping) or not all(
                field in stock for field in ("symbol", "ex_date", "rate")
            ):
                stock_rows_unusable += 1
                continue
            try:
                stock_date = date.fromisoformat(stock["ex_date"])
                stock_rate = _rate(stock, "rate", positive=False)
                stock_security = holder(stock["symbol"], previous_session(stock_date))
                if stock_security is None:
                    stock_rows_unusable += 1
                    continue
                stock_rates[(stock_security, stock_date)].add(stock_rate)
                label = f"{stock['symbol']} {stock_date.isoformat()} {stock_rate}"
                if not 1 < stock_rate < rules.stock_dividend_max_rate:
                    stock_refused.append(f"{label} (rate)")
                    continue
                low = high = stock_date
                for _ in range(rules.stock_dividend_split_sessions):
                    low, high = previous_session(low), next_session(high)
                if any(
                    low <= day <= high
                    for key in (("security", stock_security), ("symbol", stock["symbol"]))
                    for day in split_days.get(key, ())
                ):
                    stock_refused.append(f"{label} (split nearby)")
                    continue
                if stock.get("id") is None:
                    stock_refused.append(f"{label} (no id)")
                    continue
                stock_action = CorporateAction(
                    security_id=stock_security,
                    action_type=ActionType.SPLIT,
                    ex_date=stock_date,
                    ratio_or_amount=stock_rate,
                    known_at=action_first_seen_known_at(stock_date),
                    source=_ACTIONS_SOURCE,
                    source_action_id=stock["id"],
                )
            except (TypeError, ValueError, DateOutOfBounds):
                stock_rows_unusable += 1
                continue
            stock_candidates.append((stock_action, label))

    def stock_echo(security_id: str, ex_date: date, amount: float) -> bool:
        rates = stock_rates.get((security_id, ex_date), set())
        return amount in rates or (
            1 < amount < rules.stock_dividend_max_rate
            and any(abs(amount - rate) <= rules.stock_dividend_echo_tolerance for rate in rates)
        )

    stock_ratio_cash = 0

    for category, rows in sorted(payload.items()):
        if category == "stock_dividends":
            if not isinstance(rows, list):
                raise ValueError(f"category {category!r} is not a list")
            continue
        if category in _SPLIT_CATEGORIES:
            action_type = ActionType.SPLIT
        elif category in _DIVIDEND_CATEGORIES:
            action_type = ActionType.DIVIDEND
        elif category in ("spin_offs", "name_changes"):
            action_type = None
        elif category in _MERGER_CATEGORIES:
            continue  # read by `_parse_mergers`
        else:
            if not isinstance(rows, list):
                raise ValueError(f"category {category!r} is not a list")
            if rows:
                unsupported.append(category)
            continue
        if not isinstance(rows, list):
            raise ValueError(f"category {category!r} is not a list")
        for row in rows:
            if category in ("spin_offs", "name_changes"):
                process_date = date.fromisoformat(row["process_date"])
                if (process_start is not None and process_date < process_start) or (
                    process_end is not None and process_date > process_end
                ):
                    continue
                if category == "spin_offs":
                    ex_date = date.fromisoformat(row["ex_date"])
                    ratio = _rate(row, "new_rate", positive=True) / _rate(
                        row, "source_rate", positive=True
                    )
                    parent = holder(row["source_symbol"], previous_session(ex_date))
                    if parent is None:
                        # #3392: a parent renamed by the distribution itself
                        # (MSGS -> MSGK) is named by its new ticker, which the
                        # master lists only from the ex-date.
                        parent = holder(row["source_symbol"], ex_date)
                    # A when-issued child (`MSGR.WI`) is resolved under its
                    # regular-way root on its own first session (#2112).
                    child = holder(regular_way_symbol(row["new_symbol"]), ex_date)
                    if parent is None:
                        unresolved.append((row["source_symbol"], ex_date))
                    else:
                        spin_parents.add((parent, ex_date))
                    if child is None:
                        unresolved.append((row["new_symbol"], ex_date))
                    if parent is None or child is None:
                        continue
                    if parent == child:
                        self_spinoff += 1
                        continue
                    spin = CorporateAction(
                        security_id=child,
                        action_type=ActionType.SPINOFF,
                        ex_date=ex_date,
                        ratio_or_amount=ratio,
                        known_at=announcement_date_known_at(process_date),
                        source=_ACTIONS_SOURCE,
                        source_action_id=parent,
                    )
                    held = spins[(child, parent)].setdefault(spin.known_at, spin)
                    if not held.same_values(spin):
                        unordered[(child, parent)] = (
                            f"{row['source_symbol']}->{row['new_symbol']} {process_date}"
                        )
                else:
                    old = row["old_symbol"]
                    new = row["new_symbol"]
                    first = process_date if is_session(process_date) else next_session(process_date)
                    new_holder = holder(new, first)
                    window_start = process_date - timedelta(days=lag_days)
                    day = window_start if is_session(window_start) else next_session(window_start)
                    old_holders: list[str] = []
                    while day < process_date:
                        found = holder(old, day)
                        if found is not None and (not old_holders or found != old_holders[-1]):
                            old_holders.append(found)
                        day = next_session(day)
                    if not old_holders:
                        # #3054: the master back-dates the new ticker (a
                        # snapshot row or first-span lead) and never lists
                        # the old one: the security holding the new symbol
                        # the session before the change is the renamed one.
                        before = previous_session(process_date)
                        if (
                            backdated is not None
                            and new_holder is not None
                            and new_holder == holder(new, before)
                            and backdated(new_holder, new, before)
                        ):
                            backdated_changes += 1
                            symbol_changes.append(
                                SymbolChange(
                                    security_id=new_holder,
                                    old_symbol=old,
                                    new_symbol=new,
                                    old_cusip=row["old_cusip"],
                                    new_cusip=row["new_cusip"],
                                    process_date=process_date,
                                    known_at=announcement_date_known_at(process_date),
                                    source=_ACTIONS_SOURCE,
                                    source_action_id=row.get("id") or "",
                                )
                            )
                            continue
                        unresolved.append((old, process_date))
                        continue
                    if new_holder is not None:
                        if new_holder not in old_holders:
                            conflict += 1
                            continue
                        security_id = new_holder
                    else:
                        old_holder = holder(old, previous_session(process_date))
                        if old_holder is None:
                            unresolved.append((old, process_date))
                            continue
                        security_id = old_holder
                        if len(old_holders) > 1 and old_holders[0] != security_id:
                            security_id = old_holders[0]
                            reused += 1
                            reused_symbols.append(f"{old}->{new}: {security_id}")
                    symbol_changes.append(
                        SymbolChange(
                            security_id=security_id,
                            old_symbol=old,
                            new_symbol=new,
                            old_cusip=row["old_cusip"],
                            new_cusip=row["new_cusip"],
                            process_date=process_date,
                            known_at=announcement_date_known_at(process_date),
                            source=_ACTIONS_SOURCE,
                            source_action_id=row.get("id") or "",
                        )
                    )
                continue
            ex_date = date.fromisoformat(row["ex_date"])
            session = previous_session(ex_date)
            resolved_id = resolve(row["symbol"], session)
            if resolved_id is None and lead is not None:
                resolved_id = lead(row["symbol"], session)
            if resolved_id is None:
                unresolved.append((row["symbol"], ex_date))
                continue
            assert action_type is not None
            if action_type is ActionType.SPLIT:
                value = _rate(row, "new_rate", positive=True) / _rate(
                    row, "old_rate", positive=True
                )
            else:
                value = _rate(row, "rate", positive=False)
                if stock_echo(resolved_id, ex_date, value):
                    stock_ratio_cash += 1
                    continue
            actions.append(
                CorporateAction(
                    security_id=resolved_id,
                    action_type=action_type,
                    ex_date=ex_date,
                    ratio_or_amount=value,
                    known_at=action_first_seen_known_at(ex_date),
                    source=_ACTIONS_SOURCE,
                    source_action_id=row.get("id"),
                )
            )
    spinoff_revisions = 0
    for identity, records in spins.items():
        if identity in unordered:
            continue
        actions.extend(records[stamp] for stamp in sorted(records))
        spinoff_revisions += len(records) - 1
    # A stock row's id must be its own: one shared with another stock row or
    # any other action is refused, never a payload-wide `ValueError` (#1618).
    other_ids = {a.source_action_id for a in actions if a.source_action_id is not None}
    stock_ids = Counter(a.source_action_id for a, _ in stock_candidates)
    for stock_action, label in stock_candidates:
        if stock_ids[stock_action.source_action_id] > 1:
            stock_refused.append(f"{label} (repeated id)")
        elif stock_action.source_action_id in other_ids:
            stock_refused.append(f"{label} (id of another action)")
        else:
            actions.append(stock_action)
            stock_dividends_stored += 1
    actions.sort(key=lambda a: (a.security_id, a.action_type.value, a.ex_date))
    # Spin-off records of one identity are revisions (#1673), distinct by
    # construction above; every other action's identity is unique.
    _require_unique([a.key for a in actions if a.action_type is not ActionType.SPINOFF], "action")
    symbol_changes.sort(key=lambda c: (c.security_id, c.process_date, c.old_symbol))
    _require_unique([c.key for c in symbol_changes], "symbol change")
    return ActionsParse(
        tuple(actions),
        tuple(unresolved),
        tuple(unsupported),
        tuple(symbol_changes),
        self_spinoff,
        reused,
        conflict,
        tuple(reused_symbols),
        stock_ratio_cash,
        stock_rows_unusable,
        stock_dividends_stored,
        tuple(stock_refused),
        spinoff_revisions=spinoff_revisions,
        spinoff_unordered=tuple(sorted(unordered.values())),
        spinoff_parents=tuple(sorted(spin_parents)),
        mergers=merged["mergers"],
        merger_rows_refused=merged["refused"],
        merger_conflict=merged["conflict"],
        merger_self=merged["self"],
        merger_unordered=merged["unordered"],
        symbol_change_backdated=backdated_changes,
    )


Fetched = tuple[Mapping[str, Any], Mapping[str, set[str]], Resolve]


@_fail_closed
def _own_rows(
    fetched: Sequence[Fetched], lead: Resolve
) -> tuple[dict[str, Any], dict[tuple[str, date], tuple[str, bool]]]:
    """One `daily_bars` payload from several requests (#1314), each with
    the ids it was made for per symbol and the `resolve` its rows are read
    with, plus the owner decided for each kept row (and whether through
    `lead`). A row is kept only from the request made for the security it
    resolves (or leads) to, so a request without `asof` never fills an old
    holder's sessions with today's holder's bars, nor an `asof` request a
    later holder's; the first request deciding a `(symbol, session)` keeps
    it. A row resolving to no security is kept once, for `parse_bars` to
    report. Every payload must carry one feed."""
    feeds = {feed_source(payload) for payload, _, _ in fetched}
    if len(feeds) != 1:
        raise ValueError(f"bar requests disagree on the feed: {sorted(feeds)}")
    merged: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    decided: dict[tuple[str, date], tuple[str, bool]] = {}
    nobody: set[tuple[str, date]] = set()
    for payload, owners, resolve in fetched:
        for symbol, rows in payload["bars"].items():
            asked = owners.get(symbol, set())
            for row in rows:
                key = (symbol, _session_of(row["t"]))
                if key in decided:
                    continue
                owner = resolve(*key)
                led = owner is None and (owner := lead(*key)) is not None
                if owner is None and key not in nobody:
                    nobody.add(key)
                    merged[symbol].append(row)
                elif owner is not None and owner in asked:
                    decided[key] = (owner, led)
                    merged[symbol].append(row)
    return {"feed": fetched[0][0]["feed"], "bars": dict(merged)}, decided


# --- the adapter -----------------------------------------------------------------


class FetchBars(Protocol):
    """`alpaca_raw.daily_bars`' shape: `asof` (#1314) is passed only when
    set, so a fetcher that never needs one may leave it out."""

    def __call__(
        self, symbols: list[str], start: date, end: date, *, asof: date | None = ...
    ) -> Mapping[str, Any]: ...


FetchActions = Callable[[list[str], date, date], Mapping[str, Any]]
#: A symbol-less merger scan over a `process_date` range (#1762).
FetchMergers = Callable[[date, date], Mapping[str, Any]]


def _default_fetch_bars(
    symbols: list[str], start: date, end: date, *, asof: date | None = None
) -> Mapping[str, Any]:
    from tradepartner.adapters import alpaca_raw

    return alpaca_raw.daily_bars(symbols, start, end, asof=asof)


def _default_fetch_actions(symbols: list[str], start: date, end: date) -> Mapping[str, Any]:
    from tradepartner.adapters import alpaca_raw

    payload: Mapping[str, Any] = alpaca_raw.corporate_actions(symbols, start, end)
    return payload


def _default_fetch_name_changes(
    symbols: list[str], start: date, end: date, *, settings: Settings
) -> Mapping[str, Any]:
    """One type-filtered, fully paged name-change request per symbol batch."""
    from alpaca.data.enums import CorporateActionsType
    from alpaca.data.requests import CorporateActionsRequest

    from tradepartner.adapters import alpaca_raw

    client = alpaca_raw._corporate_actions_client(settings)
    batches = [
        client.get_corporate_actions(
            CorporateActionsRequest(
                symbols=batch,
                types=[CorporateActionsType.NAME_CHANGE],
                start=start,
                end=end,
                limit=None,
            )
        )
        for batch in alpaca_raw._symbol_batches(symbols, settings)
    ]
    return alpaca_raw._merge_batches(alpaca_raw._drop_actions_seen_in_earlier_batches(batches))


def _default_fetch_mergers(start: date, end: date, *, settings: Settings) -> Mapping[str, Any]:
    """One symbol-less, fully paged request for the three merger types over
    the `process_date` range `[start, end]` (spec "Mergers", #1762)."""
    from alpaca.data.enums import CorporateActionsType

    from tradepartner.adapters import alpaca_raw

    return alpaca_raw.corporate_actions_scan(
        [
            CorporateActionsType.CASH_MERGER,
            CorporateActionsType.STOCK_MERGER,
            CorporateActionsType.STOCK_AND_CASH_MERGER,
        ],
        start,
        end,
        settings=settings,
    )


def _transient(exc: BaseException) -> bool:
    """Whether an error on a request to Alpaca is worth asking again (#1676,
    #3631): a timeout, a dropped connection (including one dropped mid-response,
    `requests.exceptions.ChunkedEncodingError`, #3760), or an API answer with a
    retry status (429, 5xx). An API refusal with any other status (401, 403,
    422), one with no status, and any other local `OSError` are permanent."""
    import requests
    from alpaca.common.exceptions import APIError

    from tradepartner.adapters.alpaca_raw import RETRY_STATUS_CODES

    if isinstance(exc, APIError):
        try:
            status = exc.status_code
        except AttributeError:  # an http error with no response attached
            return False
        return status is not None and status in RETRY_STATUS_CODES
    return isinstance(
        exc,
        (
            requests.Timeout,
            requests.ConnectionError,
            requests.exceptions.ChunkedEncodingError,  # #3760, not a ConnectionError
            ConnectionError,
            TimeoutError,
        ),
    )


class AlpacaPriceSource(PriceSource):
    """`PriceSource` over Alpaca: asks for every symbol the requested
    securities traded under in the range, parses, and keeps only the
    requested securities and range.

    A row served under a symbol outside that symbol's span (Alpaca serves
    a renamed company's history under both symbols, #104) resolves to no
    requested span and is left out; so is a placeholder bar. The parse
    reports of the latest call stay on `last_bars_report` and
    `last_actions_report` (unresolved rows and unsupported categories),
    for ingest to count or refuse. `fetch_bars` and
    `fetch_actions` default to `alpaca_raw` (network, owner's keys); tests
    pass recorded payloads. Construction loads the packaged
    `dividend_reviews.csv` and `spinoff_splits.csv` and raises `ReviewsError`
    or `SpinoffSplitsError` if one is malformed.
    """

    def __init__(
        self,
        resolver: ListingResolver,
        *,
        fetch_bars: FetchBars = _default_fetch_bars,
        fetch_actions: FetchActions = _default_fetch_actions,
        fetch_name_changes: FetchActions | None = None,
        fetch_mergers: FetchMergers | None = None,
        settings: Settings | None = None,
        fill_handovers: bool = False,
        reviewed: Sequence[ReviewedGroup] | None = None,
        spinoff_splits: Sequence[SpinoffSplit] | None = None,
        reviewed_spinoffs: Sequence[ReviewedSpinoff] | None = None,
    ) -> None:
        self._resolver = resolver
        # #3392: spin-offs read from filings that the feed may not carry.
        self._reviewed_spinoffs: tuple[ReviewedSpinoff, ...] = (
            _packaged_reviewed_spinoffs() if reviewed_spinoffs is None else tuple(reviewed_spinoffs)
        )
        # #3058: a split row reviewed as a spin-off (the repair deleted it) is
        # never stored again; the packaged list unless a test hands its own.
        listed = spinoff_split_list.spinoff_splits() if spinoff_splits is None else spinoff_splits
        self._spinoff_splits: dict[tuple[str, str], tuple[date, float]] = {
            row.identity: (row.ex_date, row.ratio) for row in listed
        }
        # #2957: a reviewed duplicate dividend repair deleted is never stored
        # again; the list is the packaged one unless a test hands its own.
        self._retracted: dict[tuple[str, str], tuple[date, float]] = dict(
            ((g.security_id, g.retract_source_action_id), (g.ex_date, g.amount))
            for g in (reviewed if reviewed is not None else reviewed_groups())
            if g.verdict == DUPLICATE
        )
        # #1314 rule 8 "Store holes": a `--fill-holes` source lands S's own
        # bars on its rule-8 windows (`ListingResolver.fill_resolve`).
        self._fill_handovers = fill_handovers
        self._resolve: Resolve = resolver.fill_resolve if fill_handovers else resolver.resolve
        self._fetch_bars = fetch_bars
        self._fetch_actions = fetch_actions
        settings = settings or get_settings()
        self._fetch_name_changes = fetch_name_changes or (
            fetch_actions
            if fetch_actions is not _default_fetch_actions
            else functools.partial(_default_fetch_name_changes, settings=settings)
        )
        self._fetch_mergers = fetch_mergers or functools.partial(
            _default_fetch_mergers, settings=settings
        )
        self._lag = timedelta(days=settings.alpaca.actions_process_lag_days)
        self._alpaca = settings.alpaca
        self._transfer = settings.master.transfer_window_sessions
        self._asof_offset = settings.alpaca.asof_offset_days
        self._probe_margin = settings.alpaca.collision_probe_margin_sessions
        self._asof_served: set[tuple[str, str]] = set()  # (security, symbol) asof found
        self._filename_collided: dict[tuple[str, str, date], bool] = {}  # (security, ticker, start)
        self._filename_reported: set[str] = set()  # labels already on a run row
        self.last_bars_report: BarsParse | None = None
        self.last_actions_report: ActionsParse | None = None
        self.last_excluded_symbols: tuple[str, ...] = ()
        self.last_filename_collisions: tuple[str, ...] = ()
        self.last_asof_fallbacks: tuple[str, ...] = ()
        self.last_asof_refused: tuple[str, ...] = ()  # #1696: no fallback after a renamer
        #: #3054: (security, session) -> the pre-rename symbol an alias answered.
        self._alias_hits: dict[tuple[str, date], str] = {}

    def _plan(
        self, security_ids: Sequence[str], start: date, end: date, *, symbols_from: date
    ) -> tuple[set[str], list[str]]:
        self.last_excluded_symbols = ()
        ids = set(check_request(security_ids, start, end))
        unknown = sorted(i for i in ids if not self._resolver.knows(i))
        if unknown:
            raise UnknownSecurityIdError(
                f"unknown security_id(s) {unknown}; resolve tickers through the security master"
            )
        tickers = {
            t
            for i in ids
            for t in self._resolver.symbols(i, symbols_from, end, handovers=self._fill_handovers)
        }
        symbols = {t: alpaca_symbol(t) for t in tickers}
        self.last_excluded_symbols = tuple(sorted(t for t, s in symbols.items() if s is None))
        return ids, sorted({s for s in symbols.values() if s is not None})

    def symbol_summary(self) -> str:
        """The latest call's master tickers not sent to Alpaca, as one line
        for the run row's message; `""` when there are none."""
        if not self.last_excluded_symbols:
            return ""
        named = ", ".join(repr(t) for t in self.last_excluded_symbols)
        return (
            f"{len(self.last_excluded_symbols)} master ticker(s) not sent to Alpaca, "
            f"not Alpaca symbols: {named}"
        )

    def bars(self, security_ids: Sequence[str], start: date, end: date) -> list[Bar]:
        """Bars of `security_ids` over `[start, end]` (#1314): a security
        holding a ticker's latest open span shares one request without
        `asof`; any other is asked with `ListingResolver.asof`, one request
        per `asof` day, and keeps only the rows on its own sessions. A
        symbol Alpaca names for no company at that `asof` falls back to
        the request without one (`last_asof_fallbacks`). A `filing_name`
        span that collides (#1597) keeps nothing in any request that
        touches it: `last_filename_collisions` lists it once per run."""
        self.last_bars_report = None
        self.last_asof_fallbacks = ()
        self.last_asof_refused = ()
        self.last_filename_collisions = ()
        ids, symbols = self._plan(security_ids, start, end, symbols_from=start)
        if not symbols:
            return []
        plain: dict[str, set[str]] = defaultdict(set)  # symbol -> ids asked without asof
        dated: dict[date, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        since: dict[tuple[str, str], date] = {}
        filings: dict[tuple[str, str], list[str]] = {}  # (security, symbol) -> collided tickers
        for security_id in sorted(ids):
            for ticker in self._resolver.symbols(
                security_id, start, end, handovers=self._fill_handovers
            ):
                symbol = alpaca_symbol(ticker)
                if symbol is None:
                    continue
                back = self._resolver.returned_from(security_id, ticker)
                day = (
                    None
                    if back is not None and start >= back  # #4103: today's line is its own
                    else self._resolver.asof(security_id, ticker, self._asof_offset)
                )
                if day is None:
                    plain[symbol].add(security_id)
                    continue
                dated[day][symbol].add(security_id)
                first = self._resolver.since(security_id, ticker) or start
                since[(security_id, symbol)] = min(first, start)
                # #1597: the verdict is read per span, once per run, from the
                # sessions after the span's end, so a request sliced to a
                # month before that end sees the same verdict as one holding
                # it (the backfill asks one month at a time).
                collided = [
                    span.ticker
                    for span in self._resolver.filing_name_spans(security_id, ticker)
                    if span.end is not None
                    and self._filing_name_collided(security_id, ticker, symbol, span, day)
                ]
                if collided:  # two master tickers can share one Alpaca symbol (#1653)
                    filings.setdefault((security_id, symbol), []).extend(collided)
        fetched: list[Fetched] = []
        fallbacks: set[str] = set()
        refused: set[str] = set()
        collisions: list[str] = []
        for day, owners in sorted(dated.items()):
            payload = self._fetch_bars(sorted(owners), start, end, asof=day)
            for security_id, symbol, ticker in self._filing_name_collisions(owners, filings):
                owners[symbol].discard(security_id)  # nothing of it stored for the span
                label = f"{security_id}:{ticker}"
                if label not in self._filename_reported:
                    self._filename_reported.add(label)  # counted once per run, on its first drop
                    collisions.append(label)
            fetched.append((payload, owners, self._resolve))
            for symbol, asked in owners.items():
                for security_id in asked:
                    if payload["bars"].get(symbol) or self._asof_serves(
                        security_id, symbol, since[(security_id, symbol)], end, day
                    ):
                        continue
                    if self._resolver.renamed_after(security_id, symbol):
                        refused.add(symbol)  # #1696: the renamer's copies, never its own
                        continue
                    plain[symbol].add(security_id)
                    fallbacks.add(symbol)
        if plain:
            # Never `fill_resolve`: today's holder's rows are no old holder's (#1314).
            fetched.append(
                (self._fetch_bars(sorted(plain), start, end), plain, self._resolver.resolve)
            )
        self.last_asof_fallbacks = tuple(sorted(fallbacks))
        self.last_asof_refused = tuple(sorted(refused))
        self.last_filename_collisions = tuple(collisions)
        payload, decided = _own_rows(fetched, self._resolver.lead)

        def owner(symbol: str, session: date, *, led: bool) -> str | None:
            found = decided.get((symbol, session))
            return found[0] if found is not None and found[1] == led else None

        parsed = parse_bars(
            payload,
            functools.partial(owner, led=False),
            functools.partial(owner, led=True),
        )
        self.last_bars_report = parsed
        return [b for b in parsed.bars if b.security_id in ids and start <= b.session <= end]

    def _asof_serves(
        self, security_id: str, symbol: str, since: date, end: date, asof: date
    ) -> bool:
        """True when Alpaca, at `asof`, serves `symbol` with any row from
        `since` (the security's first day under it) to `end`: it knows the
        company, and an empty window is the company not trading (a span
        that ends late, #1314), never a cue to ask today's holder. Asked
        once per security and symbol while the answer is yes; never past
        `end`."""
        key = (security_id, symbol)
        if key not in self._asof_served and self._fetch_bars([symbol], since, end, asof=asof)[
            "bars"
        ].get(symbol):
            self._asof_served.add(key)
        return key in self._asof_served

    @_fail_closed  # the probe's payload is read before `parse_bars`' own checks
    def _filing_name_collided(
        self, security_id: str, ticker: str, symbol: str, span: TickerSpan, asof: date
    ) -> bool:
        """True when `span` — a `filing_name` span with an end asked with
        `asof` — **collides** (#1597; spec "Collisions, the done-test for a
        written row"): the symbol asked with `asof` serves a traded bar more
        than `master.transfer_window_sessions` XNYS sessions after the
        span's end, so the prefix read from the filing's own names is
        another company's live symbol, serving that company's bars.

        The verdict is the span's, never the request's: it is read once per
        `(security, ticker, span)` per run (cached like `_asof_served`) from
        a fetch over the sessions after the span's end through the
        window plus `alpaca.collision_probe_margin_sessions` (never past the
        run's day), every one known at the run. The backfill asks a month at a time, so
        a month before the span's end holds no bar past that end while the
        wrong bars it reads are the other company's: only a probe past the
        end sees them, and the horizon is the span's, not the request's, so
        the verdict is the same in every month."""
        key = (security_id, ticker, span.start)
        if key not in self._filename_collided:
            assert span.end is not None  # its caller passes an ended span
            after = next_session(span.end)
            reach = after  # the last session the rule can need, plus the margin (#1653)
            for _ in range(self._transfer + self._probe_margin):
                reach = next_session(reach)
            horizon = min(reach, self._resolver.run_day)
            served: Iterable[Mapping[str, Any]] = ()
            if after <= horizon:
                served = self._fetch_bars([symbol], after, horizon, asof=asof)["bars"].get(
                    symbol, ()
                )
            traded = tuple(_traded_sessions(served))
            self._filename_collided[key] = any(
                _sessions_after(span.end, session, self._transfer + 1) >= self._transfer + 1
                for session in traded
            )
        return self._filename_collided[key]

    def _filing_name_collisions(
        self, owners: Mapping[str, set[str]], listings: Mapping[tuple[str, str], Sequence[str]]
    ) -> list[tuple[str, str, str]]:
        """`(security_id, symbol, ticker)` of every colliding `filing_name`
        span among this `asof` request's owners (#1597):

        `listings` carries each asked `(security, symbol)` pair's master
        tickers `_filing_name_collided` judged colliding; nothing of a
        colliding span's payload is stored for it, in this request and in
        every later one that touches the span."""
        collided: list[tuple[str, str, str]] = []
        for (security_id, symbol), tickers in sorted(listings.items()):
            if security_id not in owners.get(symbol, ()):
                continue
            collided.extend((security_id, symbol, ticker) for ticker in tickers)
        return collided

    def resolution_summary(self) -> str:
        """The resolver's `ResolverReport` line, plus the rows of the latest
        `bars` and `corporate_actions` calls that resolved to no security,
        and last (the run row's length cut takes it first) `symbol_summary`."""
        line = self._resolver.report.summary()
        if self.last_bars_report is not None:
            line += f"; {len(self.last_bars_report.unresolved)} bar rows unresolved"
        if self.last_asof_fallbacks:
            named = ", ".join(self.last_asof_fallbacks)
            line += f"; {len(self.last_asof_fallbacks)} symbol(s) asked without asof: {named}"
        if self.last_asof_refused:
            named = ", ".join(self.last_asof_refused)
            line += (
                f"; {len(self.last_asof_refused)} symbol(s) unknown at asof and taken "
                f"by a later renamer, nothing stored: {named}"
            )
        if self.last_filename_collisions:
            named = ", ".join(self.last_filename_collisions)
            line += f"; {len(self.last_filename_collisions)} colliding filing_name span(s): {named}"
        if self.last_actions_report is not None:
            line += f"; {len(self.last_actions_report.unresolved)} action rows unresolved"
            if self.last_actions_report.stock_ratio_cash:
                line += (
                    f"; {self.last_actions_report.stock_ratio_cash} stock-ratio cash row(s) skipped"
                )
            if self.last_actions_report.reviewed_duplicates_refused:
                line += (
                    f"; {self.last_actions_report.reviewed_duplicates_refused} reviewed "
                    "duplicate dividend(s) refused"
                )
            if echoes := self.last_actions_report.spinoff_echo_splits_refused:
                line += (
                    f"; {len(echoes)} split row(s) refused as the parent's same-day "
                    f"spin-off: {', '.join(echoes)}"
                )
            if self.last_actions_report.reviewed_spinoff_splits_refused:
                line += (
                    f"; {self.last_actions_report.reviewed_spinoff_splits_refused} reviewed "
                    "spin-off split row(s) refused"
                )
            if self.last_actions_report.stock_rows_unusable:
                line += (
                    f"; {self.last_actions_report.stock_rows_unusable} "
                    "stock-dividend row(s) unusable"
                )
            if refused := self.last_actions_report.stock_rows_refused:
                line += f"; {len(refused)} stock-dividend row(s) refused: {', '.join(refused)}"
            if self.last_actions_report.stock_dividends_stored:
                line += (
                    f"; {self.last_actions_report.stock_dividends_stored} "
                    "stock-dividend row(s) stored as split"
                )
            if malformed := self.last_actions_report.malformed_categories:
                line += f"; malformed {', '.join(malformed)} category skipped"
            if unanswered := self.last_actions_report.unanswered_categories:
                line += (
                    f"; {', '.join(unanswered)} request unanswered (transport error), "
                    "asked again next run"
                )
            if self.last_actions_report.self_spinoff:
                line += f"; {self.last_actions_report.self_spinoff} self spin-off(s)"
            if self.last_actions_report.spinoff_revisions:
                line += (
                    f"; {self.last_actions_report.spinoff_revisions} spin-off revision(s) "
                    "in one payload"
                )
            if unordered := self.last_actions_report.spinoff_unordered:
                line += (
                    f"; {len(unordered)} spin-off(s) with differing rows on one process "
                    f"date left out: {', '.join(unordered)}"
                )
            if self.last_actions_report.spinoffs_unrequested:
                line += (
                    f"; {self.last_actions_report.spinoffs_unrequested} spin-off(s) of "
                    "unrequested securities dropped"
                )
            if self.last_actions_report.symbol_change_reused:
                named = ", ".join(self.last_actions_report.reused_symbols)
                line += (
                    f"; {self.last_actions_report.symbol_change_reused} symbol change(s) "
                    f"with reused tickers: {named}"
                )
            if self.last_actions_report.symbol_change_conflict:
                line += (
                    f"; {self.last_actions_report.symbol_change_conflict} symbol change conflict(s)"
                )
            if aliased := self.last_actions_report.aliased:
                line += (
                    f"; {len(aliased)} action(s) under a pre-rename symbol: {', '.join(aliased)}"
                )
            if self.last_actions_report.symbol_change_backdated:
                line += (
                    f"; {self.last_actions_report.symbol_change_backdated} symbol change(s) "
                    "of a back-dated ticker stored under its new symbol's holder"
                )
        if symbols := self.symbol_summary():
            line += f"; {symbols}"
        return line

    def _action_lead(self, ticker: str, session: date) -> str | None:
        """A corporate action's lead (#974: a first-span lead, never a rename
        lead), else the pre-rename alias of a stored name change (#3054)."""
        found = self._resolver.lead(ticker, session, actions=True)
        if found is not None:
            return found
        aliased = self._resolver.action_alias(ticker, session)
        if aliased is not None:
            self._alias_hits[(aliased, session)] = ticker
        return aliased

    def corporate_actions(
        self, security_ids: Sequence[str], start: date, end: date
    ) -> list[CorporateAction]:
        self.last_actions_report = None
        self._alias_hits = {}
        check_request(security_ids, start, end)
        symbols_from = previous_session(start)  # an action resolves on the session before it
        ids, symbols = self._plan(security_ids, start, end, symbols_from=symbols_from)
        # #3054: an action row carries the symbol of its day, so a renamed
        # security's pre-rename symbol (a stored name change) is asked too.
        aliases = {
            symbol
            for security_id in ids
            for symbol in self._resolver.alias_symbols(security_id, symbols_from, end)
        }
        symbols = sorted({*symbols, *aliases})
        if not symbols:
            return []
        # Alpaca's window is on process_date, which trails the ex-date.
        fetched = self._fetch_actions(symbols, start - self._lag, end + self._lag)
        payload = {
            category: rows
            for category, rows in fetched.items()
            if category not in ("name_changes", "spin_offs", *_MERGER_CATEGORIES)
        }
        lead = self._action_lead  # #974: no rename lead; #3054: the old symbol's alias
        parsed = parse_corporate_actions(
            payload,
            self._resolver.resolve_action,  # #1696: no action on a renamer's old ticker
            lead,
            process_start=start - self._lag,
            process_end=end + self._lag,
            lag_days=self._lag.days,
            stock_rules=self._alpaca,
        )
        # #1506 (T172b/c): spin-offs are parsed on their own, so the split and
        # dividend parse above is the one main had, byte for byte, and a
        # malformed spin-off row is counted on the report instead of failing
        # the day's splits and dividends. A spin-off is kept by its
        # process_date (the parser's range), whatever its ex-date.
        spin_offs = fetched.get("spin_offs")
        if spin_offs:
            try:
                spins = parse_corporate_actions(
                    {"spin_offs": spin_offs},
                    self._resolver.resolve_action,
                    lead,
                    process_start=start - self._lag,
                    process_end=end + self._lag,
                    lag_days=self._lag.days,
                    stock_rules=self._alpaca,
                )
            except ValueError:
                parsed = replace(parsed, malformed_categories=("spin_offs",))
            else:
                parsed = replace(
                    parsed,
                    actions=tuple(
                        sorted(
                            parsed.actions + spins.actions,
                            key=lambda a: (a.security_id, a.action_type.value, a.ex_date),
                        )
                    ),
                    unresolved=parsed.unresolved + spins.unresolved,
                    spinoff_parents=spins.spinoff_parents,
                    self_spinoff=spins.self_spinoff,
                    spinoff_revisions=spins.spinoff_revisions,
                    spinoff_unordered=spins.spinoff_unordered,
                )
        # #1673: a spin-off is kept when its child or its parent (the
        # `source_action_id`, T64 convention) was requested, so a partial
        # request (a backfill or replay subset) asking for the parent alone
        # keeps it; one of neither is dropped and counted.
        kept: list[CorporateAction] = []
        unrequested = 0
        reviewed_refused = 0
        # #3058: a spin-off is not a split. A split row of a security on the
        # ex-date of its own spin-off in this answer is that spin-off's echo;
        # a reviewed identity with its reviewed values is one judged so.
        # #3392: a reviewed spin-off of a requested child or parent whose
        # ex-date is in the window; the feed's row of the same identity wins.
        fed = {
            (a.security_id, a.source_action_id)
            for a in parsed.actions
            if a.action_type is ActionType.SPINOFF
        }
        added = [
            r.action
            for r in self._reviewed_spinoffs
            if start <= r.ex_date <= end
            and (r.child_security_id in ids or r.parent_security_id in ids)
            and r.identity not in fed
        ]
        # A parent split on a reviewed spin-off's ex-date is its echo too.
        spin_parents = {
            *parsed.spinoff_parents,
            *((r.source_action_id or "", r.ex_date) for r in added),
        }
        echo_refused: list[str] = []
        reviewed_spin_refused = 0
        # The reviewed key uses exact stored DOUBLE amounts, as in
        # equal_amount_groups. Another retract id cannot stand in for a kept id.
        kept_paid = {
            (x.security_id, x.ex_date, x.ratio_or_amount)
            for x in parsed.actions
            if x.action_type is ActionType.DIVIDEND
            and self._retracted.get((x.security_id, x.source_action_id or ""))
            != (x.ex_date, x.ratio_or_amount)
        }
        for a in parsed.actions:
            if a.action_type is ActionType.SPINOFF:
                if a.security_id in ids or a.source_action_id in ids:
                    kept.append(a)
                else:
                    unrequested += 1
            elif (
                a.security_id in ids
                and a.action_type in (ActionType.SPLIT, ActionType.DIVIDEND)
                and start <= a.ex_date <= end
            ):
                if (
                    a.action_type is ActionType.DIVIDEND
                    and self._retracted.get((a.security_id, a.source_action_id or ""))
                    == (a.ex_date, a.ratio_or_amount)
                    and (a.security_id, a.ex_date, a.ratio_or_amount) in kept_paid
                ):
                    reviewed_refused += 1  # #2957: reviewed as a duplicate, repair deleted it
                elif a.action_type is ActionType.SPLIT and (a.security_id, a.ex_date) in (
                    spin_parents
                ):
                    echo_refused.append(f"{a.security_id} {a.ex_date} {a.ratio_or_amount!r}")
                elif a.action_type is ActionType.SPLIT and self._spinoff_splits.get(
                    (a.security_id, a.source_action_id or "")
                ) == (a.ex_date, a.ratio_or_amount):
                    reviewed_spin_refused += 1
                else:
                    kept.append(a)
        kept.extend(added)
        aliased = tuple(
            f"{a.security_id} {a.action_type.value} {a.ex_date.isoformat()} under "
            f"{self._alias_hits[(a.security_id, previous_session(a.ex_date))]}"
            for a in kept
            if a.action_type in (ActionType.SPLIT, ActionType.DIVIDEND)
            and (a.security_id, previous_session(a.ex_date)) in self._alias_hits
        )
        self.last_actions_report = replace(
            parsed,
            spinoffs_unrequested=unrequested,
            reviewed_duplicates_refused=reviewed_refused,
            aliased=aliased,
            spinoff_echo_splits_refused=tuple(echo_refused),
            reviewed_spinoff_splits_refused=reviewed_spin_refused,
            reviewed_spinoffs_added=len(added),
        )
        return kept

    def symbol_changes(
        self, security_ids: Sequence[str], start: date, end: date
    ) -> list[SymbolChange]:
        self.last_actions_report = None
        check_request(security_ids, start, end)
        ids, symbols = self._plan(security_ids, start, end, symbols_from=start - self._lag)
        if not symbols:
            return []
        try:
            payload = self._fetch_name_changes(symbols, start, end)
            parsed = parse_corporate_actions(
                {"name_changes": payload.get("name_changes", [])},
                self._resolver.resolve,
                functools.partial(self._resolver.lead, actions=True),
                process_start=start,
                process_end=end,
                lag_days=self._lag.days,
                backdated=self._resolver.backdated,  # #3054
            )
        except (ValueError, TypeError, AttributeError):
            # #1506: a malformed name-change response (a bad row, a non-dict
            # page, one id returned differently by two batches) is counted on the report and
            # never fails the daily run that asked for it (its bars and
            # splits are already fetched); the actions backfill refuses it.
            self.last_actions_report = ActionsParse(
                (), (), (), malformed_categories=("name_changes",)
            )
            return []
        except Exception as exc:
            # #1676: a transient network or API error on this request is
            # tolerated the same way: the day's prices land, a warning is
            # counted, and the window (`ingest._fetch_prices`: from one lag
            # before the month) asks again next run, so no unanswered day is
            # skipped. #3631: a permanent one (a refused key, a request built
            # wrong, a local OSError) fails the chunk instead.
            if not _transient(exc):
                raise
            self.last_actions_report = ActionsParse(
                (), (), (), unanswered_categories=("name_changes",)
            )
            return []
        self.last_actions_report = parsed
        return [change for change in parsed.symbol_changes if change.security_id in ids]

    def mergers(self, start: date, end: date) -> list[Merger]:
        """Mergers with `start <= process_date <= end` (spec "Mergers",
        #1762): one symbol-less request, because an acquiree is usually
        delisted before Alpaca processes its record and a per-symbol request
        would almost never ask for it. Only rows whose acquiree (and, for a
        stock kind, acquirer) resolve are returned; the rest are on
        `last_actions_report`. A malformed response or a transient transport
        error is counted there and returns nothing, as for name changes
        (#1506, #1676); the next run's range still covers the days. A
        permanent error raises (#3631)."""
        self.last_actions_report = None
        check_request([], start, end)
        try:
            payload = self._fetch_mergers(start, end)
            parsed = parse_corporate_actions(
                {c: payload.get(c, []) for c in _MERGER_CATEGORIES},
                self._resolver.resolve_action,  # #1696: no action on a renamer's old ticker
                functools.partial(self._resolver.lead, actions=True),
                process_start=start,
                process_end=end,
            )
        except (ValueError, TypeError, AttributeError):
            self.last_actions_report = ActionsParse(
                (), (), (), malformed_categories=tuple(_MERGER_CATEGORIES)
            )
            return []
        except Exception as exc:
            if not _transient(exc):  # #3631: only a transient error is tolerated
                raise
            self.last_actions_report = ActionsParse(
                (), (), (), unanswered_categories=tuple(_MERGER_CATEGORIES)
            )
            return []
        self.last_actions_report = parsed
        return list(parsed.mergers)
