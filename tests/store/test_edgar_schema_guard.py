"""Guard for #4029: an EDGAR-derived table change must come with an EDGAR_SCHEMA_VERSION bump.

The build fingerprint carries `EDGAR_SCHEMA_VERSION`, not `CURRENT_SCHEMA_VERSION`, so a
migration to any other table forces no reseed. The risk is the reverse: a migration that
does change an EDGAR-derived table without the bump would let a stale seed pass the gate.
The check is deterministic and cheap: build the schema in memory, hash the columns and
constraints of the EDGAR-derived tables, and compare with the pin recorded beside the
`EDGAR_SCHEMA_VERSION` it was reviewed under.

When this fails: if an EDGAR-derived table changed shape or meaning, bump
`build_fingerprint.EDGAR_SCHEMA_VERSION`; either way, update the pin below in the same
commit, so the reviewer sees the decision. A migration that touches only other tables
leaves this test green and needs no edit.
"""

from __future__ import annotations

import hashlib

import duckdb

from tradepartner.store import build_fingerprint, schema

#: Tables the EDGAR build writes or reads as derived facts.
EDGAR_DERIVED_TABLES = (
    "classifications",
    "delisting_reasons",
    "delistings",
    "edgar_filers",
    "edgar_index_files",
    "facts",
    "filing_events",
    "filing_index",
    "filing_index_pending",
    "listings",
    "master_underived",
    "retracted_rows",
    "sec_filing_events",
    "sec_form4_transactions",
    "securities",
    "snapshot_sightings",
    "statement_facts",
    "successor_chains",
    "symbol_changes",
)

#: Every store schema version needs a reviewed note: does it change an EDGAR-derived
#: table's shape or data meaning (then `EDGAR_SCHEMA_VERSION` must have been bumped)?
#: A data-only rewrite of a derived table shows in no shape digest, so it needs a
#: bump and a note here. Add the new version's line when `CURRENT_SCHEMA_VERSION` moves.
REVIEWED_SCHEMA_VERSIONS = {
    49: "retracted_rows added; EDGAR_SCHEMA_VERSION 49 is the seeded version",
    50: (
        "v50: retracted_rows table_name CHECK admits securities and successor_chains (T425). "
        "No column, default or derivation rule changed, so the EDGAR build's output for the "
        "same inputs is unchanged and EDGAR_SCHEMA_VERSION stays 49 (orchestrator, 2026-12-05)."
    ),
    51: (
        "v51: additive underived_checks state table (#4050, DP4d): the CIKs each underived "
        "check covered. No EDGAR-derived table's columns, constraints or derivation changed "
        "(the shape pin holds), so EDGAR_SCHEMA_VERSION stays 49."
    ),
    52: (
        "v52: work_units added, the data-processing-v2 unit ledger (#4056, DP4b). A state "
        "table, not EDGAR-derived: no EDGAR-derived table's shape or data changes, so "
        "EDGAR_SCHEMA_VERSION stays 49 (spec #4035 'Data / interfaces')."
    ),
}

#: (EDGAR_SCHEMA_VERSION, sha256 of the derived tables' shape) as reviewed.
REVIEWED_SHAPE = (
    49,
    "afed31cfb0382672f44b0adb8f92920ca499a69a7c5d202ab6e3877761d2d1bf",
)


def _shape_digest() -> str:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    names = ", ".join(f"'{t}'" for t in EDGAR_DERIVED_TABLES)
    columns = conn.execute(
        "SELECT table_name, ordinal_position, column_name, data_type, is_nullable, "
        "COALESCE(column_default, '') "
        f"FROM information_schema.columns WHERE table_name IN ({names}) "
        "ORDER BY 1, 2"
    ).fetchall()
    constraints = conn.execute(
        "SELECT table_name, constraint_type, COALESCE(constraint_text, '') "
        f"FROM duckdb_constraints() WHERE table_name IN ({names}) ORDER BY 1, 2, 3"
    ).fetchall()
    return hashlib.sha256(repr((columns, constraints)).encode()).hexdigest()


def test_every_derived_table_exists() -> None:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    found = {
        row[0]
        for row in conn.execute("SELECT table_name FROM information_schema.tables").fetchall()
    }
    assert set(EDGAR_DERIVED_TABLES) <= found


def test_derived_table_shape_matches_the_reviewed_pin() -> None:
    version, digest = REVIEWED_SHAPE
    assert version == build_fingerprint.EDGAR_SCHEMA_VERSION, (
        "EDGAR_SCHEMA_VERSION moved: update REVIEWED_SHAPE with it"
    )
    assert _shape_digest() == digest, (
        "an EDGAR-derived table changed: bump build_fingerprint.EDGAR_SCHEMA_VERSION "
        "(or record why not) and update REVIEWED_SHAPE"
    )


def test_current_schema_version_has_a_reviewed_note() -> None:
    assert schema.CURRENT_SCHEMA_VERSION in REVIEWED_SCHEMA_VERSIONS, (
        "CURRENT_SCHEMA_VERSION moved: add a REVIEWED_SCHEMA_VERSIONS note saying whether "
        "an EDGAR-derived table changed (shape or data) and bump EDGAR_SCHEMA_VERSION if so"
    )
