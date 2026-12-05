"""Copy an old id's splits and dividends to its repair successor (#4127).

`repair.repair_resolution` copies an old id's bars to its `<cik>@<date>`
repair successor before retracting them (#3474). These two queries do the same
for a split or dividend key `(security_id, ex_date)` the successor lacks, so a
retracted payment lands on the company's id rather than on no id. The copy keeps
every column but `security_id` and `ingested_at`, so its `known_at` stays the
moment the source published the action: no row becomes visible earlier than
the original did.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime

import duckdb

Key = tuple[str, date]


def holds_action(
    conn: duckdb.DuckDBPyConnection,
    security_id: str,
    ex_date: date,
    source: str,
    action_types: Sequence[str],
) -> bool:
    """Whether `security_id` has a stored `source` row of `action_types` on
    `ex_date`, any revision."""
    return bool(
        conn.execute(
            "SELECT 1 FROM corporate_actions WHERE security_id = ? AND ex_date = ? "
            "AND source = ? AND action_type IN (SELECT unnest(?)) LIMIT 1",
            [security_id, ex_date, source, list(action_types)],
        ).fetchone()
    )


def holds_identity(
    conn: duckdb.DuckDBPyConnection, security_id: str, source_action_id: str, source: str
) -> bool:
    """Whether `security_id` has a stored `source` row of the action identity
    `source_action_id`, on any ex-date and any revision."""
    return bool(
        conn.execute(
            "SELECT 1 FROM corporate_actions WHERE security_id = ? AND source_action_id = ? "
            "AND source = ? LIMIT 1",
            [security_id, source_action_id, source],
        ).fetchone()
    )


def identity_ex_dates(
    conn: duckdb.DuckDBPyConnection,
    security_id: str,
    source_action_id: str,
    source: str,
    action_types: Sequence[str],
) -> frozenset[date]:
    """Every ex-date on which `security_id` stores a `source` row of
    `action_types` with identity `source_action_id` (a `<type>@<ex_date>`
    stand-in for an id-less row names that one date)."""
    kind, at, day = source_action_id.partition("@")
    if at and kind in action_types:
        try:
            return frozenset({date.fromisoformat(day)})
        except ValueError:
            pass
    rows = conn.execute(
        "SELECT DISTINCT ex_date FROM corporate_actions WHERE security_id = ? "
        "AND source_action_id = ? AND source = ? AND action_type IN (SELECT unnest(?))",
        [security_id, source_action_id, source, list(action_types)],
    ).fetchall()
    return frozenset(d for (d,) in rows)


def action_identities(
    conn: duckdb.DuckDBPyConnection,
    keys: Iterable[Key],
    source: str,
    action_types: Sequence[str],
) -> dict[Key, frozenset[str]]:
    """The `source_action_id`s each key `(security_id, ex_date)` holds among
    its `source` rows of `action_types` (an empty id reads as the key itself)."""
    out: dict[Key, frozenset[str]] = {}
    for sid, ex_date in keys:
        rows = conn.execute(
            "SELECT DISTINCT source_action_id, action_type FROM corporate_actions "
            "WHERE security_id = ? AND ex_date = ? AND source = ? "
            "AND action_type IN (SELECT unnest(?))",
            [sid, ex_date, source, list(action_types)],
        ).fetchall()
        out[(sid, ex_date)] = frozenset(
            str(aid) if aid else f"{kind}@{ex_date}" for aid, kind in rows
        )
    return out


def copy_actions(
    conn: duckdb.DuckDBPyConnection,
    moves: Mapping[Key, str],
    source: str,
    action_types: Sequence[str],
    at: datetime,
) -> int:
    """Copy every revision of each `moves` key's `source` rows of
    `action_types` to its successor, with `ingested_at` set to `at`. Returns
    the rows written. Runs on the caller's transaction."""
    written = 0
    for (sid, ex_date), successor in sorted(moves.items()):
        [before] = conn.execute("SELECT count(*) FROM corporate_actions").fetchone() or (0,)
        conn.execute(
            "INSERT INTO corporate_actions (security_id, action_type, ex_date, "
            "ratio_or_amount, announced_at, source_action_id, cancelled, known_at, "
            "ingested_at, source, provenance) "
            "SELECT ?, action_type, ex_date, ratio_or_amount, announced_at, "
            "source_action_id, cancelled, known_at, ?, source, provenance "
            "FROM corporate_actions WHERE security_id = ? AND ex_date = ? AND source = ? "
            "AND action_type IN (SELECT unnest(?))",
            [successor, at, sid, ex_date, source, list(action_types)],
        )
        [after] = conn.execute("SELECT count(*) FROM corporate_actions").fetchone() or (0,)
        written += int(after) - int(before)
    return written
