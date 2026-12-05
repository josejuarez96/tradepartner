"""The reviewed list of equal-amount cash dividend groups (#1613).

Alpaca sometimes carries one declared cash dividend as two records under two
ids, and ingest stores both (spec req 5's first-seen rule): two live
`dividend` rows of one security with one `ex_date` and one
`ratio_or_amount`. Not every such pair is a duplicate (Ford's 2025-02-18
$0.15 is a regular and a supplemental dividend, both paid), and no stored or
raw field separates the classes, so ingest never dedupes. Each group is
judged from evidence outside the feed and recorded here, one row per group,
in the packaged file `dividend_reviews.csv` (spec amendment 2026-10-12,
"The reviewed list"):

- `duplicate`: one entitlement stored twice; `retract_source_action_id`
  names the greater of the two ids in string order, which
  `repair.retract_dividends` deletes under a named data release;
- `distinct`: two declared payments of equal amount, both kept;
- `unresolved`: the evidence cannot settle it, kept and reported.

Every listed group was reviewed as exactly two identities. `reviewed_groups`
reads the file (refusing a malformed one, naming the row) and
`equal_amount_groups` is the pure rule the health check and the paper
reconciliation apply to the live rows: per `(security_id, ex_date,
ratio_or_amount)` the identities and their class. Amounts compare by exact
equality with the stored `DOUBLE`, never a tolerance.

A security that declares a base and a supplemental dividend of equal amount on
one ex-date every period (PNNT, #3462) would need a hand row per period. Its
recurring pair entry in `dividend_recurring_pairs.csv` replaces that: from the
entry's start ex-date, a same-ex-date group of that security is accepted when
the live rows of the day are exactly the entry's group size, all of one
amount. Any other size, or a differing amount on the day, stays a violation.
The accepted risk, a true duplicate hiding inside such a pair, is bounded to
that one security and stated in the entry's evidence.

Alpaca also sends one payment as a combined record beside its legs (base plus
variable or special) under separate ids, all of different amounts (#4098: RLI
2026-11-30 stores 3.00, 0.18 and 3.18). `combined_groups` is the rule for that
shape: on one `(security_id, ex_date)`, a live dividend whose amount equals
the sum of two or more of the security's other live dividends that day is a
combined row, and its key `(security_id, ex_date, amount)` is a group the
reviewed list must explain, with the same verdicts: `duplicate` naming the
combined id (the legs are the payment), `distinct` (all paid), `unresolved`.
The sum is compared to float noise only (`SUM_REL_TOL`), never a business
tolerance. `dividend_groups` is both rules together, the one the health check
and the reviewed-list gate of the total-return reads apply.
"""

from __future__ import annotations

import csv
import io
import itertools
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from importlib import resources
from typing import Final, Literal, cast

import polars as pl

from tradepartner.calendar import is_session

Verdict = Literal["duplicate", "distinct", "unresolved"]
GroupClass = Literal["violation", "accepted", "unresolved", "pending", "repaired"]

DUPLICATE: Final = "duplicate"
DISTINCT: Final = "distinct"
UNRESOLVED: Final = "unresolved"
VERDICTS: Final[frozenset[str]] = frozenset({DUPLICATE, DISTINCT, UNRESOLVED})

#: The file's columns, in order.
COLUMNS: Final = (
    "security_id",
    "ex_date",
    "amount",
    "verdict",
    "retract_source_action_id",
    "ticker",
    "evidence",
)
#: The identities every listed group was reviewed as.
REVIEWED_IDENTITIES: Final = 2
_FILE: Final = "dividend_reviews.csv"
_PAIRS_FILE: Final = "dividend_recurring_pairs.csv"
#: The recurring-pair file's columns, in order.
PAIR_COLUMNS: Final = ("security_id", "start_ex_date", "group_size", "ticker", "evidence")

#: `(security_id, ex_date, amount)`.
GroupKey = tuple[str, date, float]

#: #4098: the relative difference within which a stored amount equals a sum of
#: other stored amounts. Float addition noise only (0.115 + 0.775 is not the
#: double 0.89); a vendor rounding difference (a fund's 0.149622 beside
#: 0.0021767 + 0.1474458 = 0.1496225) is no match. Not a business threshold.
SUM_REL_TOL: Final = 1e-9
#: #4098: a day with more live dividend identities than this matches a combined
#: row only against the sum of all the others, never every subset (the store's
#: busiest day held 6 in 2026-12).
MAX_SUBSET_IDENTITIES: Final = 12


class ReviewsError(ValueError):
    """The reviewed list is malformed; the message names the row."""


@dataclass(frozen=True)
class ReviewedGroup:
    """One adjudicated equal-amount group of the reviewed list."""

    security_id: str
    ex_date: date
    amount: float
    verdict: Verdict
    #: The id `repair.retract_dividends` deletes; empty unless `duplicate`.
    retract_source_action_id: str
    #: The listing at the ex-date, for the reader (empty when none resolves).
    ticker: str
    evidence: str

    @property
    def key(self) -> GroupKey:
        """`(security_id, ex_date, amount)`."""
        return (self.security_id, self.ex_date, self.amount)


def _row(line: int, raw: dict[str, str]) -> ReviewedGroup:
    def fail(why: str) -> ReviewsError:
        return ReviewsError(f"{_FILE} line {line}: {why}")

    sid = raw["security_id"].strip()
    if not sid:
        raise fail("empty security_id")
    try:
        ex_date = date.fromisoformat(raw["ex_date"].strip())
    except ValueError:
        raise fail(f"ex_date {raw['ex_date']!r} is not a date") from None
    if not is_session(ex_date):
        raise fail(f"ex_date {ex_date} is not an XNYS session")
    try:
        amount = float(raw["amount"])
    except ValueError:
        raise fail(f"amount {raw['amount']!r} is not a number") from None
    if not math.isfinite(amount) or amount <= 0:
        raise fail(f"amount {raw['amount']!r} is not positive")
    verdict = raw["verdict"].strip()
    if verdict not in VERDICTS:
        raise fail(f"verdict {verdict!r} is not one of {sorted(VERDICTS)}")
    retract = raw["retract_source_action_id"].strip()
    if verdict == DUPLICATE and not retract:
        raise fail("a duplicate row needs retract_source_action_id")
    if verdict != DUPLICATE and retract:
        raise fail(f"a {verdict} row has a retract_source_action_id")
    return ReviewedGroup(
        security_id=sid,
        ex_date=ex_date,
        amount=amount,
        verdict=cast(Verdict, verdict),
        retract_source_action_id=retract,
        ticker=raw["ticker"].strip(),
        evidence=raw["evidence"].strip(),
    )


def parse_reviews(text: str) -> tuple[ReviewedGroup, ...]:
    """The reviewed groups in the CSV `text` (the packaged file's format),
    in file order. Raises `ReviewsError`, naming the line, on another header,
    a short or long row, a verdict outside `VERDICTS`, an `ex_date` that is
    not an XNYS session, a non-positive amount, a retract id on a row that
    is not `duplicate` or none on one that is, a key listed twice, or a
    retract id assigned to two groups of one security."""
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None or tuple(header) != COLUMNS:
        raise ReviewsError(f"{_FILE} line 1: header {header!r} is not {list(COLUMNS)}")
    groups: list[ReviewedGroup] = []
    seen: dict[GroupKey, int] = {}
    retracts: dict[tuple[str, str], tuple[GroupKey, int]] = {}
    for values in reader:
        line = reader.line_num
        if not values:
            continue
        if len(values) != len(COLUMNS):
            raise ReviewsError(f"{_FILE} line {line}: {len(values)} fields, not {len(COLUMNS)}")
        group = _row(line, dict(zip(COLUMNS, values, strict=True)))
        if (first := seen.get(group.key)) is not None:
            raise ReviewsError(
                f"{_FILE} line {line}: key {group.key} is listed again (line {first})"
            )
        if group.verdict == DUPLICATE:
            retract_key = (group.security_id, group.retract_source_action_id)
            if (prior := retracts.get(retract_key)) is not None:
                raise ReviewsError(
                    f"{_FILE} line {line}: retract id {group.retract_source_action_id!r} "
                    f"belongs to groups {prior[0][0]} {prior[0][1]} {prior[0][2]} "
                    f"(line {prior[1]}) and {group.security_id} {group.ex_date} {group.amount}"
                )
            retracts[retract_key] = (group.key, line)
        seen[group.key] = line
        groups.append(group)
    return tuple(groups)


def reviewed_groups() -> tuple[ReviewedGroup, ...]:
    """The packaged reviewed list (`parse_reviews` over
    `tradepartner/store/dividend_reviews.csv`)."""
    text = resources.files("tradepartner.store").joinpath(_FILE).read_text(encoding="utf-8")
    return parse_reviews(text)


@dataclass(frozen=True)
class RecurringPair:
    """One security that pays `group_size` equal-amount dividends on one
    ex-date every period (#3462), from `start_ex_date` on."""

    security_id: str
    start_ex_date: date
    group_size: int
    ticker: str
    #: The declaration pattern that makes the group distinct, and the risk taken.
    evidence: str


def parse_recurring_pairs(text: str) -> tuple[RecurringPair, ...]:
    """The recurring-pair entries in the CSV `text`, in file order. Raises
    `ReviewsError`, naming the line, on another header, a short or long row,
    an empty id or evidence, a start that is not an XNYS session, a group size
    below 2, or a security listed twice."""
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None or tuple(header) != PAIR_COLUMNS:
        raise ReviewsError(f"{_PAIRS_FILE} line 1: header {header!r} is not {list(PAIR_COLUMNS)}")
    out: list[RecurringPair] = []
    seen: dict[str, int] = {}
    for values in reader:
        line = reader.line_num
        if not values:
            continue

        def fail(why: str, line: int = line) -> ReviewsError:
            return ReviewsError(f"{_PAIRS_FILE} line {line}: {why}")

        if len(values) != len(PAIR_COLUMNS):
            raise fail(f"{len(values)} fields, not {len(PAIR_COLUMNS)}")
        raw = dict(zip(PAIR_COLUMNS, values, strict=True))
        sid = raw["security_id"].strip()
        if not sid:
            raise fail("empty security_id")
        try:
            start = date.fromisoformat(raw["start_ex_date"].strip())
        except ValueError:
            raise fail(f"start_ex_date {raw['start_ex_date']!r} is not a date") from None
        if not is_session(start):
            raise fail(f"start_ex_date {start} is not an XNYS session")
        try:
            size = int(raw["group_size"])
        except ValueError:
            raise fail(f"group_size {raw['group_size']!r} is not an integer") from None
        if size < REVIEWED_IDENTITIES:
            raise fail(f"group_size {size} is below {REVIEWED_IDENTITIES}")
        evidence = raw["evidence"].strip()
        if not evidence:
            raise fail("empty evidence")
        if (first := seen.get(sid)) is not None:
            raise fail(f"security {sid} is listed again (line {first})")
        seen[sid] = line
        out.append(RecurringPair(sid, start, size, raw["ticker"].strip(), evidence))
    return tuple(out)


def recurring_pairs() -> tuple[RecurringPair, ...]:
    """The packaged recurring-pair entries (`parse_recurring_pairs` over
    `tradepartner/store/dividend_recurring_pairs.csv`)."""
    text = resources.files("tradepartner.store").joinpath(_PAIRS_FILE).read_text(encoding="utf-8")
    return parse_recurring_pairs(text)


@dataclass(frozen=True)
class Identity:
    """One live vendor record of a group: its id and when it became known."""

    source_action_id: str
    known_at: datetime


@dataclass(frozen=True)
class Leg(Identity):
    """#4098: one live record a combined row is the sum of, with its own amount."""

    amount: float


@dataclass(frozen=True)
class EqualAmountGroup:
    """One `(security_id, ex_date, amount)` key and its class under the
    reviewed list (`equal_amount_groups`, or `combined_groups` when `legs`
    is not empty)."""

    security_id: str
    ex_date: date
    amount: float
    #: The live identities on the key, sorted by id.
    identities: tuple[Identity, ...]
    group_class: GroupClass
    #: The reviewed row, or None for an unlisted key.
    reviewed: ReviewedGroup | None
    #: #4098: for a combined row's key, the other live records of the day its
    #: amount is the sum of, sorted by id; empty for an equal-amount key.
    legs: tuple[Leg, ...] = ()

    @property
    def key(self) -> GroupKey:
        """`(security_id, ex_date, amount)`."""
        return (self.security_id, self.ex_date, self.amount)


_LISTED_CLASS: Final[dict[str, GroupClass]] = {
    DISTINCT: "accepted",
    UNRESOLVED: "unresolved",
    DUPLICATE: "pending",
}


def equal_amount_groups(
    live_dividend_rows: pl.DataFrame,
    reviewed: Iterable[ReviewedGroup],
    recurring: Iterable[RecurringPair] | None = None,
) -> tuple[EqualAmountGroup, ...]:
    """Classify every equal-amount cash dividend key of the live rows
    against the reviewed list (spec amendment 2026-10-12, "The health rule").

    `live_dividend_rows` is `store.asof.live_actions_as_of`'s frame (one row
    per identity, the latest revision, not cancelled); rows whose
    `action_type` is not `dividend` are ignored. An identity is `(security_id,
    source_action_id)` (the action type and ex-date stand in for an empty
    id, as in the store). The key is `(security_id, ex_date,
    ratio_or_amount)`, compared exactly; `known_at` and `source_action_id`
    are never part of it, so two identities known at different times are one
    key. Per key:

    - more than one identity and not listed: `violation`, unless a
      `recurring` entry covers it (#3462): the security has an entry,
      the ex-date is on or after its start, and the live dividend rows of
      the security on that ex-date number exactly the entry's group size, all
      of this key's amount: `accepted`, carrying a `distinct` row built from
      the entry. A group of another size, or a differing amount on the day,
      stays a `violation`. `recurring` defaults to the packaged entries. Only
      the rows passed are read (already as-of `t`), so a row not yet known
      never joins a pair and the entry adds no later knowledge;
    - listed with exactly two identities: `accepted` (`distinct`),
      `unresolved`, or `pending` (`duplicate`: not repaired yet);
    - a listed `duplicate` with one identity: `repaired`;
    - listed with any other count of at least one: `violation` (a third
      record, or one leg of a real pair gone);
    - a listed `duplicate` whose two identities lack the retract id, or
      whose one identity is the retract id: `violation` (the vendor
      reissued a record, or the kept one is gone), never pending or
      repaired.
    - a listed `duplicate` whose retract id is live under another key (the
      vendor re-sent it with a noisy amount or another ex-date, #2980)
      beside another live identity on the reviewed or the new ex-date:
      that key and every key of those identities are `violation`, the
      re-sent key carrying the reviewed row (one payment stored twice, as
      `execution.reconcile_run` finds it); a re-sent retract id alone on
      its ex-dates (the kept id gone) is one payment, not returned.

    A key with one identity that is not listed, and a listed key with none
    (a store that never held it), are not returned. Sorted by key. A listed
    key whose one live identity is a combined row of its day (#4098) is
    returned here as before (a `violation` when it names that id), so a caller
    of this rule alone fails closed on it; `dividend_groups` drops it and
    leaves it to `combined_groups`."""
    identities = _identities(live_dividend_rows)
    listed: dict[GroupKey, ReviewedGroup] = {group.key: group for group in reviewed}
    re_sent = _re_sent_retracts(identities, listed.values())
    entries = {e.security_id: e for e in (recurring_pairs() if recurring is None else recurring)}
    on_day: dict[tuple[str, date], int] = defaultdict(int)
    for day_key, day_found in identities.items():
        on_day[(day_key[0], day_key[1])] += len(day_found)
    out: list[EqualAmountGroup] = []
    for key in sorted(identities.keys() | listed.keys()):
        found = identities.get(key, {})
        group = listed.get(key)
        count = len(found)
        group_class: GroupClass
        if key in re_sent and count:
            group_class = "violation"  # #2980: one payment, a retract id re-sent beside it
            group = group if group is not None else re_sent[key]
        elif group is None:
            if count <= 1:
                continue
            entry = entries.get(key[0])
            if (
                entry is not None
                and key[1] >= entry.start_ex_date
                and count == entry.group_size == on_day[(key[0], key[1])]
            ):
                group_class = "accepted"  # #3462: the security's recurring base plus supplemental
                group = ReviewedGroup(
                    key[0], key[1], key[2], DISTINCT, "", entry.ticker, entry.evidence
                )
            else:
                group_class = "violation"
        elif count == 0:
            continue
        elif group.verdict == DUPLICATE and (
            (count == REVIEWED_IDENTITIES) != (group.retract_source_action_id in found)
        ):
            group_class = "violation"  # the reviewed ids changed, or the kept one is gone
        elif count == REVIEWED_IDENTITIES:
            group_class = _LISTED_CLASS[group.verdict]
        elif count == 1 and group.verdict == DUPLICATE:
            group_class = "repaired"
        else:
            group_class = "violation"
        out.append(
            EqualAmountGroup(
                security_id=key[0],
                ex_date=key[1],
                amount=key[2],
                identities=tuple(Identity(i, k) for i, k in sorted(found.items())),
                group_class=group_class,
                reviewed=group,
            )
        )
    return tuple(out)


def _identities(live_dividend_rows: pl.DataFrame) -> dict[GroupKey, dict[str, datetime]]:
    """Per `(security_id, ex_date, amount)` of the live `dividend` rows, each
    identity's id and `known_at`."""
    identities: dict[GroupKey, dict[str, datetime]] = defaultdict(dict)
    dividends = live_dividend_rows.filter(pl.col("action_type") == "dividend")
    for row in dividends.select(
        "security_id", "ex_date", "ratio_or_amount", "source_action_id", "known_at"
    ).iter_rows():
        sid, ex_date, amount, action_id, known_at = row
        key: GroupKey = (str(sid), ex_date, float(amount))
        identities[key][str(action_id)] = known_at
    return identities


def _combined(
    identities: Mapping[GroupKey, Mapping[str, datetime]],
) -> dict[GroupKey, set[tuple[str, float]]]:
    """#4098: per combined row's key, the `(id, amount)` legs it is the sum of.

    On each `(security_id, ex_date)` with three or more live identities, a
    record whose amount is positive and equals (`SUM_REL_TOL`) the sum of two or
    more of the day's other records is combined; every subset is tried up to
    `MAX_SUBSET_IDENTITIES` records on the day, beyond that only all the others.
    Its legs are the records of every matching subset that are not themselves
    combined. Exact keys, so two combined records of one amount share a key."""
    days: dict[tuple[str, date], list[tuple[str, float]]] = defaultdict(list)
    for (sid, ex_date, amount), found in identities.items():
        days[(sid, ex_date)].extend((action_id, amount) for action_id in found)
    out: dict[GroupKey, set[tuple[str, float]]] = {}
    for (sid, ex_date), records in days.items():
        if len(records) < 3:
            continue
        records.sort()
        matched: dict[tuple[str, float], set[tuple[str, float]]] = {}
        for record in records:
            if record[1] <= 0:
                continue
            others = [other for other in records if other is not record]
            subsets: Iterable[tuple[tuple[str, float], ...]] = (
                itertools.chain.from_iterable(
                    itertools.combinations(others, size) for size in range(2, len(others) + 1)
                )
                if len(records) <= MAX_SUBSET_IDENTITIES
                else (tuple(others),)
            )
            legs = {
                leg
                for subset in subsets
                if math.isclose(math.fsum(a for _, a in subset), record[1], rel_tol=SUM_REL_TOL)
                for leg in subset
            }
            if legs:
                matched[record] = legs
        for record, legs in matched.items():
            out.setdefault((sid, ex_date, record[1]), set()).update(legs - matched.keys())
    return out


def combined_groups(
    live_dividend_rows: pl.DataFrame, reviewed: Iterable[ReviewedGroup]
) -> tuple[EqualAmountGroup, ...]:
    """#4098: classify every combined dividend row of the live rows (module
    docstring) against the reviewed list, one group per combined key
    `(security_id, ex_date, amount)`: its identities are the combined records,
    `legs` the records they sum. `live_dividend_rows` is as in
    `equal_amount_groups` (already as-of `t`, so a record not yet known never
    makes or joins a group). Per key:

    - not listed: `violation`;
    - a listed `duplicate` whose retract id is the key's one identity:
      `pending` (the legs are the payment; repaired once the id is gone and the
      day holds no combined row, so not returned);
    - any other listed `duplicate` (two combined records, or the retract id
      not the combined one): `violation`;
    - listed `distinct`: `accepted`; `unresolved`: `unresolved`.

    Sorted by key."""
    identities = _identities(live_dividend_rows)
    listed: dict[GroupKey, ReviewedGroup] = {group.key: group for group in reviewed}
    out: list[EqualAmountGroup] = []
    for key, legs in sorted(_combined(identities).items()):
        found = identities[key]
        group = listed.get(key)
        group_class: GroupClass
        if group is None:
            group_class = "violation"
        elif group.verdict == DUPLICATE:
            pending = len(found) == 1 and group.retract_source_action_id in found
            group_class = "pending" if pending else "violation"
        else:
            group_class = _LISTED_CLASS[group.verdict]
        out.append(
            EqualAmountGroup(
                security_id=key[0],
                ex_date=key[1],
                amount=key[2],
                identities=tuple(Identity(i, k) for i, k in sorted(found.items())),
                group_class=group_class,
                reviewed=group,
                legs=tuple(
                    Leg(action_id, identities[(key[0], key[1], amount)][action_id], amount)
                    for action_id, amount in sorted(legs)
                ),
            )
        )
    return tuple(out)


def dividend_groups(
    live_dividend_rows: pl.DataFrame,
    reviewed: Iterable[ReviewedGroup],
    recurring: Iterable[RecurringPair] | None = None,
) -> tuple[EqualAmountGroup, ...]:
    """Every group the reviewed list must explain: `equal_amount_groups` and
    `combined_groups` over the same live rows, sorted by key (an equal-amount
    key sorts before a combined key of the same amount). A listed key holding
    one live identity that is a combined row is `combined_groups`' alone: the
    equal-amount rule's class for it (a lost leg) is dropped."""
    reviewed = tuple(reviewed)
    listed = {group.key for group in reviewed}
    combined = combined_groups(live_dividend_rows, reviewed)
    combined_keys = {group.key for group in combined}
    groups = (
        *(
            group
            for group in equal_amount_groups(live_dividend_rows, reviewed, recurring)
            if not (
                group.key in listed and len(group.identities) == 1 and group.key in combined_keys
            )
        ),
        *combined,
    )
    return tuple(sorted(groups, key=lambda g: (g.key, bool(g.legs))))


def _re_sent_retracts(
    identities: dict[GroupKey, dict[str, datetime]], reviewed: Iterable[ReviewedGroup]
) -> dict[GroupKey, ReviewedGroup]:
    """#2980: the keys `equal_amount_groups` fails because a listed
    `duplicate`'s retract id is live under a key other than its reviewed one
    beside another live identity of the security on the reviewed or the new
    ex-date: the re-sent key and every such partner's key, each mapped to
    the reviewed row. Keys compare exactly, never with a tolerance."""
    by_day: dict[tuple[str, date], list[tuple[str, GroupKey]]] = defaultdict(list)
    where: dict[tuple[str, str], GroupKey] = {}
    for key, found in identities.items():
        for action_id in found:
            by_day[(key[0], key[1])].append((action_id, key))
            where[(key[0], action_id)] = key
    out: dict[GroupKey, ReviewedGroup] = {}
    for group in reviewed:
        if group.verdict != DUPLICATE:
            continue
        retract = group.retract_source_action_id
        moved = where.get((group.security_id, retract))
        if moved is None or moved == group.key:
            continue
        partners = {
            partner_key
            for ex_date in (group.ex_date, moved[1])
            for action_id, partner_key in by_day.get((group.security_id, ex_date), ())
            if action_id != retract
        }
        if partners:
            for flagged in (moved, *partners):
                out.setdefault(flagged, group)
    return out
