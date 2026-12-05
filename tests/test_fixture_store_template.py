"""The worker template must match a fresh build and remain isolated."""

from collections.abc import Callable
from pathlib import Path

import duckdb
import pytest
from conftest import _FIXTURES_UNIVERSE_DIR, load_chain_overlay, load_universe_fixtures

from tradepartner.store import schema
from tradepartner.store.db import configure_connection


def _catalog(conn: duckdb.DuckDBPyConnection) -> dict[str, list[tuple[object, ...]]]:
    catalog = {}
    for name in (
        "duckdb_tables()",
        "duckdb_views()",
        "duckdb_sequences()",
        "duckdb_functions()",
        "duckdb_indexes()",
        "duckdb_constraints()",
    ):
        columns = [
            column[0]
            for column in conn.execute(f"SELECT * FROM {name} LIMIT 0").description
            if column[0] != "database_name" and not column[0].endswith("_oid")
        ]
        where = (
            " WHERE internal = false"
            if name
            in (
                "duckdb_tables()",
                "duckdb_views()",
                "duckdb_functions()",
            )
            else ""
        )
        catalog[name] = conn.execute(
            f"SELECT {', '.join(columns)} FROM {name}{where} ORDER BY ALL"
        ).fetchall()
    return catalog


def test_template_catalog_and_rows_match_fresh_build(
    _template_store_path: Callable[[str], Path],
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    with duckdb.connect(":memory:") as fresh:
        configure_connection(fresh)
        schema.init_schema(fresh)
        load_universe_fixtures(fresh, _FIXTURES_UNIVERSE_DIR)
        with duckdb.connect(str(_template_store_path("plain")), read_only=True) as template:
            assert _catalog(template) == _catalog(fresh)
            assert _catalog(fixture_store) == _catalog(fresh)
            tables = [row[0] for row in fresh.execute("SHOW TABLES").fetchall()]
            for table in tables:
                assert template.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone() == (
                    fresh.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
                )
                assert fixture_store.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone() == (
                    fresh.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
                )


def test_fixture_store_is_private_copy(
    fixture_store: duckdb.DuckDBPyConnection,
    _template_store_path: Callable[[str], Path],
) -> None:
    fixture_store.execute("CREATE TABLE template_isolation_probe (value INTEGER)")
    with duckdb.connect(str(_template_store_path("plain")), read_only=True) as template:
        assert template.execute(
            "SELECT COUNT(*) FROM duckdb_tables() WHERE table_name = 'template_isolation_probe'"
        ).fetchone() == (0,)


def test_schema_patch_before_store_request_uses_fresh_build(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    _template_store_path: Callable[[str], Path],
) -> None:
    _template_store_path("plain")
    original = schema.init_schema
    calls = 0

    def counted(conn: duckdb.DuckDBPyConnection) -> None:
        nonlocal calls
        calls += 1
        original(conn)

    monkeypatch.setattr(schema, "init_schema", counted)
    request.getfixturevalue("fixture_store")
    assert calls == 1


def test_chain_template_matches_fresh_overlay(
    _template_store_path: Callable[[str], Path],
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    with duckdb.connect(":memory:") as fresh:
        configure_connection(fresh)
        schema.init_schema(fresh)
        load_universe_fixtures(fresh, _FIXTURES_UNIVERSE_DIR)
        load_chain_overlay(fresh)
        with duckdb.connect(str(_template_store_path("chain")), read_only=True) as template:
            for conn in (template, chain_fixture_store):
                assert conn.execute("SELECT * FROM successor_chains ORDER BY ALL").fetchall() == (
                    fresh.execute("SELECT * FROM successor_chains ORDER BY ALL").fetchall()
                )
