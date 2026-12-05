"""Stored price coverage used to choose SEC ownership-form subjects."""

import duckdb


def security_ciks(conn: duckdb.DuckDBPyConnection) -> frozenset[str]:
    """All stored security CIKs, the established Form 4 bulk subject set."""
    return frozenset(
        cik for (cik,) in conn.execute("SELECT DISTINCT cik FROM securities").fetchall()
    )


def priced_ciks(conn: duckdb.DuckDBPyConnection) -> frozenset[str]:
    """CIKs with a stored bar. This selects EDGAR requests, not a point-in-time fact."""
    return frozenset(
        cik
        for (cik,) in conn.execute(
            "SELECT DISTINCT s.cik FROM securities AS s "
            "WHERE EXISTS (SELECT 1 FROM prices_daily AS p "
            "WHERE p.security_id = s.security_id)"
        ).fetchall()
    )
