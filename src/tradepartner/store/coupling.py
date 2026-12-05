"""Coupling components: the CIKs a batch must build together (#4035 req 4).

Data processing v2 builds EDGAR derived stages in batches of CIKs. A batch is
a set of **coupling components**, not a CIK range, so a batched build sees
the same cross-CIK inputs a full build sees. Two CIKs are coupled,
transitively, when any of these holds (spec `data-processing-v2.md` req 4):

- **Chain.** A `master.chains` entry or a stored `successor_chains` row pairs
  them (predecessor and successor CIK).
- **Reused ticker.** Both held one ticker, in the stored listings or the stored
  snapshot history (`listings` rows, `snapshot_sightings`), and one CIK's span
  on it ends and the other's starts within `master.snapshot_relisting_lag_days`
  days. A CIK's span on a ticker runs from the earliest to the latest day the
  store shows it holding the ticker: a listing row's `valid_from`, a
  snapshot-provenance listing row's or a sighting's fetch day (ET), and a Form
  25 `effective_on` that ended one of its securities on an exchange where it
  listed the ticker. Overlapping spans are coupled too (a gap below zero).
- **Split-off pair** (a superset of the spec's list, #4049): both CIKs have a
  `filing`-provenance listing row on one (ticker, exchange), at any distance in
  time. `store.master._split_offs` compares exactly these rows across CIKs with
  no window (Liberty Media's LLYVA and LLYVK, listed by a new CIK two years
  after the old issuer's last row), so the relisting window alone would let a
  batch cut a pair the full build joins. These edges come from stored rows
  only: a pair a pending build creates is found by `pair_holders`, which DP5
  calls on the built rows. The split-off end sentinel ticker couples nothing.
- **Rename holder** (also beyond the spec's list): a `symbol_changes` row's
  CIK and every other CIK whose listings show its new symbol, at any time
  distance, the `held_by` set `master.stored_rename_changes` reads.
- **Co-registrant accession.** One accession with an issuer-form row
  (`master.issuer_forms`) is listed under two or more CIKs in `filing_index`,
  read by `filing_index.ciks_by_accession`. FSN co-registrants are these. A
  Form 25-NSE's exchange copy (listed under the exchange that filed it, which
  the adapter drops before the master sees it) is not a co-registrant, or
  every name one exchange delisted would share one component.
- **Benchmark.** Every CIK a benchmark ticker (`benchmarks`) resolves to, from
  a stored `benchmark` securities row or a stored listing or sighting of the
  ticker, is in one component, since the master's benchmark rows are chosen
  across them.

Every read is of rows known at ``at``, so a component never depends on a row
stored later. The edges come from SQL; the closure is a union-find in Python
over the edges only, never over the whole store. The result is deterministic:
components are ordered by their least CIK.

Not point-in-time data: a component is a scheduling fact, never stored and
never read by a backtest.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from datetime import datetime

import duckdb

from tradepartner.config import Settings, parse_chains
from tradepartner.store.asof import _validate_t
from tradepartner.store.filing_index import ciks_by_accession
from tradepartner.store.master import SPLIT_OFF_END_TICKER

#: The CIK of a master `security_id`: the id before its `:` class separator or
#: its `@` successor separator, as `store.master.security_cik`.
_SQL_SECURITY_CIK = "regexp_extract({col}, '^[^:@]*')"

#: Each stored security's CIK, as its `securities` rows give it (a benchmark's
#: `BENCH:<ticker>` id names no CIK of its own).
_SECURITY_CIKS = """
    SELECT DISTINCT security_id, cik FROM securities WHERE known_at <= $at
"""

#: Every (cik, ticker, day) the store shows a CIK holding a ticker, known at
#: `$at`: listing starts, snapshot fetch days, sightings, and the Form 25
#: effective day that ended a security on an exchange it listed the ticker on.
_TICKER_DAYS = f"""
    WITH ids AS ({_SECURITY_CIKS}),
    rows AS (
        SELECT l.security_id, l.ticker, l.exchange, l.valid_from, l.known_at, l.provenance
        FROM listings l WHERE l.known_at <= $at AND l.ticker <> $sentinel
    ),
    owned AS (
        SELECT coalesce(ids.cik, {_SQL_SECURITY_CIK.format(col="rows.security_id")}) AS cik,
               rows.*
        FROM rows LEFT JOIN ids USING (security_id)
    )
    SELECT cik, ticker, valid_from AS day FROM owned
    UNION ALL
    SELECT cik, ticker, CAST(known_at AT TIME ZONE 'America/New_York' AS DATE) FROM owned
    WHERE provenance IN ('snapshot', 'snapshot_static')
    UNION ALL
    SELECT cik, ticker, CAST(known_at AT TIME ZONE 'America/New_York' AS DATE)
    FROM snapshot_sightings WHERE known_at <= $at
    UNION ALL
    SELECT owned.cik, owned.ticker, d.effective_on
    FROM owned JOIN delistings d
      ON d.security_id = owned.security_id AND d.exchange = owned.exchange
    WHERE d.known_at <= $at
"""

#: CIK pairs whose spans on one ticker lie within `$lag` days of each other.
_TICKER_PAIRS = f"""
    WITH days AS ({_TICKER_DAYS}),
    spans AS (
        SELECT cik, ticker, min(day) AS first_day, max(day) AS last_day
        FROM days GROUP BY cik, ticker
    )
    SELECT DISTINCT a.cik, b.cik
    FROM spans a JOIN spans b ON a.ticker = b.ticker AND a.cik < b.cik
    WHERE b.first_day <= a.last_day + $lag AND a.first_day <= b.last_day + $lag
"""

#: CIK pairs with `filing`-provenance listing rows on one (ticker, exchange)
#: known at `$at`: the rows `master._split_offs` compares across CIKs.
_SPLIT_OFF_PAIRS = f"""
    WITH ids AS ({_SECURITY_CIKS}),
    filed AS (
        SELECT DISTINCT
            coalesce(ids.cik, {_SQL_SECURITY_CIK.format(col="l.security_id")}) AS cik,
            l.ticker, l.exchange
        FROM listings l LEFT JOIN ids USING (security_id)
        WHERE l.known_at <= $at AND l.provenance = 'filing' AND l.ticker <> $sentinel
    )
    SELECT DISTINCT a.cik, b.cik
    FROM filed a JOIN filed b
      ON a.ticker = b.ticker AND a.exchange = b.exchange AND a.cik < b.cik
"""

#: Stored successor-chain pairs known at `$at`, retracted ones included: a
#: retracted chain still shapes the next build's comparison with the store.
_CHAIN_PAIRS = f"""
    SELECT DISTINCT {_SQL_SECURITY_CIK.format(col="predecessor_id")},
                    {_SQL_SECURITY_CIK.format(col="successor_id")}
    FROM successor_chains WHERE known_at <= $at
"""

#: A Form 25-NSE row listed under the exchange that filed it (the accession
#: prefix): the "exchange copy" `edgar_source._exchange_copy` drops before
#: the master sees it (#4009), so it couples nothing.
_EXCHANGE_COPY = (
    "(form IN ('25-NSE', '25-NSE/A') "
    "AND TRY_CAST(left(accession, 10) AS BIGINT) = TRY_CAST(cik AS BIGINT))"
)

#: Accessions with an issuer-form row listed under two or more CIKs at `$at`,
#: exchange copies not counted, with the exchange-copy CIKs to drop.
#: `candidates` first narrows `filing_index` with cheap aggregates keyed on the
#: accession's hash: an issuer-form row and two CIKs at all. A hash collision only
#: adds a candidate, and the outer aggregate decides on the accession itself, so
#: the rows are the same; the distinct-count and list aggregates then run over the
#: candidates alone, not every row (#4075: 5.2 s to 0.7 s on the 340k-CIK store).
_SHARED_ACCESSIONS = f"""
    WITH candidates AS (
        SELECT hash(accession) AS h FROM filing_index WHERE known_at <= $at
        GROUP BY 1
        HAVING min(cik) <> max(cik) AND bool_or(list_contains($forms::VARCHAR[], form))
    )
    SELECT accession, coalesce(list(DISTINCT cik) FILTER (WHERE {_EXCHANGE_COPY}), [])
    FROM filing_index
    WHERE known_at <= $at AND hash(accession) IN (SELECT h FROM candidates)
    GROUP BY accession
    HAVING count(DISTINCT cik) FILTER (WHERE NOT {_EXCHANGE_COPY}) >= 2
       AND bool_or(list_contains($forms::VARCHAR[], form))
"""

#: (renamed CIK, holder CIK) pairs known at `$at`: a `symbol_changes` row's
#: CIK and every other CIK whose listings show its new symbol, the `held_by`
#: set `master.stored_rename_changes` judges at any time distance.
_RENAME_PAIRS = f"""
    WITH ids AS ({_SECURITY_CIKS}),
    changes AS (
        SELECT DISTINCT
            coalesce(ids.cik, {_SQL_SECURITY_CIK.format(col="c.security_id")}) AS cik,
            c.new_symbol
        FROM symbol_changes c LEFT JOIN ids USING (security_id)
        WHERE c.known_at <= $at
    ),
    holders AS (
        SELECT DISTINCT
            coalesce(ids.cik, {_SQL_SECURITY_CIK.format(col="l.security_id")}) AS cik,
            l.ticker
        FROM listings l LEFT JOIN ids USING (security_id)
        WHERE l.known_at <= $at
    )
    SELECT DISTINCT c.cik, h.cik
    FROM changes c JOIN holders h ON h.ticker = c.new_symbol AND h.cik <> c.cik
"""

#: CIKs holding stored `filing` listing rows on given (ticker, exchange) pairs.
_PAIR_HOLDERS = f"""
    WITH ids AS ({_SECURITY_CIKS})
    SELECT DISTINCT coalesce(ids.cik, {_SQL_SECURITY_CIK.format(col="l.security_id")})
    FROM listings l LEFT JOIN ids USING (security_id)
    WHERE l.known_at <= $at AND l.provenance = 'filing'
      AND list_contains($pairs::VARCHAR[], l.ticker || chr(31) || l.exchange)
"""

#: CIKs a benchmark ticker resolves to at `$at`.
_BENCHMARK_CIKS = f"""
    WITH ids AS ({_SECURITY_CIKS})
    SELECT DISTINCT cik FROM securities WHERE benchmark AND known_at <= $at
    UNION
    SELECT DISTINCT coalesce(ids.cik, {_SQL_SECURITY_CIK.format(col="l.security_id")})
    FROM listings l LEFT JOIN ids USING (security_id)
    WHERE l.known_at <= $at AND list_contains($tickers::VARCHAR[], l.ticker)
    UNION
    SELECT DISTINCT cik FROM snapshot_sightings
    WHERE known_at <= $at AND list_contains($tickers::VARCHAR[], ticker)
"""


class _Union:
    """Union-find over CIK strings, path-halving, least CIK as the root."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def find(self, cik: str) -> str:
        parent = self._parent
        parent.setdefault(cik, cik)
        while parent[cik] != cik:
            parent[cik] = parent[parent[cik]]
            cik = parent[cik]
        return cik

    def seen(self) -> list[str]:
        return list(self._parent)

    def join(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            low, high = (ra, rb) if ra < rb else (rb, ra)
            self._parent[high] = low


def coupling_edges(
    conn: duckdb.DuckDBPyConnection, settings: Settings, *, at: datetime
) -> list[tuple[str, ...]]:
    """Every coupling group known at ``at``, each a tuple of two or more CIKs
    that must share a component (req 4): chain pairs, reused-ticker pairs,
    split-off pairs, rename-holder pairs, each co-registrant accession's CIKs, and the benchmark
    CIKs. Sorted, so the result is deterministic. A bare date raises
    `TypeError`, a naive datetime `ValueError`."""
    at = _validate_t(at)
    groups: set[tuple[str, ...]] = set()

    def add(ciks: Iterable[str]) -> None:
        # A `BENCH:<ticker>` id with no `securities` row resolves to no CIK.
        group = tuple(sorted({cik for cik in ciks if cik.isdigit()}))
        if len(group) >= 2:
            groups.add(group)

    for predecessor, successor, _ in parse_chains(settings.master.chains):
        add((_cik(predecessor), _cik(successor)))
    for pair in conn.execute(_CHAIN_PAIRS, {"at": at}).fetchall():
        add(pair)
    lag = settings.master.snapshot_relisting_lag_days
    sentinel = {"at": at, "sentinel": SPLIT_OFF_END_TICKER}
    for pair in conn.execute(_TICKER_PAIRS, sentinel | {"lag": lag}).fetchall():
        add(pair)
    for pair in conn.execute(_SPLIT_OFF_PAIRS, sentinel).fetchall():
        add(pair)
    if "symbol_changes" in {row[0] for row in conn.execute("SHOW TABLES").fetchall()}:
        for pair in conn.execute(_RENAME_PAIRS, {"at": at}).fetchall():
            add(pair)
    forms = sorted(settings.master.issuer_forms)
    copies = {
        accession: frozenset(found)
        for accession, found in conn.execute(
            _SHARED_ACCESSIONS, {"at": at, "forms": forms}
        ).fetchall()
    }
    if copies:
        for accession, ciks in ciks_by_accession(conn, at, forms=(), accessions=copies).items():
            add(ciks - copies.get(accession, frozenset()))
    tickers = sorted(settings.benchmarks)
    if tickers:
        add(
            cik
            for (cik,) in conn.execute(_BENCHMARK_CIKS, {"at": at, "tickers": tickers}).fetchall()
        )
    return sorted(groups)


def pair_holders(
    conn: duckdb.DuckDBPyConnection,
    pairs: Collection[tuple[str, str]],
    *,
    at: datetime,
) -> frozenset[str]:
    """The CIKs with a stored `filing` listing row known at ``at`` on any of
    ``pairs`` (ticker, exchange). The stored-row split-off edge cannot see a
    pair a pending build creates (a new issuer's first cover page reusing an
    old issuer's ticker, LLYVA's shape): DP5 passes a batch's *built*
    `filing` pairs here, adds the components of any CIK returned outside the
    batch, and prepares again until nothing new is added, so `_split_offs`
    sees the old issuer as a full build does."""
    at = _validate_t(at)
    keys = sorted({f"{ticker}\x1f{exchange}" for ticker, exchange in pairs})
    if not keys:
        return frozenset()
    found = conn.execute(_PAIR_HOLDERS, {"at": at, "pairs": keys}).fetchall()
    return frozenset(cik for (cik,) in found if cik.isdigit())


def _cik(security_id: str) -> str:
    """The CIK of a `<cik>` or `<cik>:<class>` chain id."""
    return security_id.partition(":")[0]


def close(ciks: Collection[str], groups: Iterable[Sequence[str]]) -> list[frozenset[str]]:
    """The components of ``ciks`` under ``groups`` (pure): each component is
    every CIK transitively coupled to one of ``ciks``, partners outside
    ``ciks`` included, so a batch builds them all. Every CIK of ``ciks`` is in
    exactly one component; an uncoupled CIK is its own. Ordered by least
    CIK."""
    union = _Union()
    for cik in ciks:
        union.find(cik)
    for group in groups:
        for other in group[1:]:
            union.join(group[0], other)
    wanted = {union.find(cik) for cik in ciks}
    members: dict[str, set[str]] = {}
    for cik in union.seen():
        root = union.find(cik)
        if root in wanted:
            members.setdefault(root, set()).add(cik)
    return [frozenset(members[root]) for root in sorted(members)]


def components(
    conn: duckdb.DuckDBPyConnection,
    ciks: Collection[str],
    settings: Settings,
    *,
    at: datetime,
) -> list[frozenset[str]]:
    """The coupling components covering ``ciks`` at ``at`` (req 4): the edges
    of `coupling_edges` closed transitively by `close`. Reads the store, so
    run it on a short read-only connection."""
    return close(ciks, coupling_edges(conn, settings, at=at))


def largest_component(found: Iterable[frozenset[str]]) -> int:
    """The size of the largest component (0 for none): req 4's check that no
    component exceeds 500 CIKs before DP5 merges."""
    return max((len(component) for component in found), default=0)


def pack(found: Sequence[frozenset[str]], limit: int) -> list[tuple[frozenset[str], ...]]:
    """Pack components, in the given (priority) order, into batches of at
    most ``limit`` CIKs (pure). A component is never split: one larger than
    ``limit`` is a batch of its own. A batch closes when the next component
    would overflow it, so order is kept. Raises `ValueError` for a limit
    below 1."""
    if limit < 1:
        raise ValueError(f"batch limit must be at least 1, got {limit}")
    batches: list[tuple[frozenset[str], ...]] = []
    current: list[frozenset[str]] = []
    size = 0
    for component in found:
        if len(component) > limit:
            if current:
                batches.append(tuple(current))
                current, size = [], 0
            batches.append((component,))
            continue
        if size + len(component) > limit:
            batches.append(tuple(current))
            current, size = [], 0
        current.append(component)
        size += len(component)
    if current:
        batches.append(tuple(current))
    return batches
