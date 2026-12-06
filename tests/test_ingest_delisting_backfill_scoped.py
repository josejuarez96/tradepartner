"""#4104: `successor_master` itself, unstubbed. It runs the real `EdgarFilingSource`
over the #2629 100-night scenario (`tests/lookahead/test_incremental_edgar.py`'s
simulated SEC) on its last night. The scoped build of one CIK, with its fetch pass,
stored-index binding and short read-only connections, derives the same securities
and listings that the full `--rebuild-index` stored for that CIK."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from lookahead.test_incremental_edgar import (
    _load,
    _NoPrices,
    _Sec,
    _settings,
    _SimSource,
    _store_under_tmp,  # noqa: F401 (module-scoped autouse guard: stores stay under tmp)
)

from tradepartner import ingest_delisting_backfill as runner
from tradepartner.config import Settings
from tradepartner.ingest import ingest_session
from tradepartner.store.asof import listings_as_of
from tradepartner.store.db import open_read_only
from tradepartner.store.master import securities_as_of

SCENARIO = Path(__file__).resolve().parent / "fixtures/edgar/incremental/scenario.json"
#: Epsilon Corp: a 10-K, an 8-K re-listed across a quarter end, then an exchange's 25-NSE.
CIK = "0000000105"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Settings, _Sec]]:
    scenario = _load(json.loads(SCENARIO.read_text()))
    sec = scenario.sec
    sec.now = datetime.combine(scenario.nights[-1], datetime.min.time()).replace(
        hour=23, minute=30, tzinfo=UTC
    )
    settings = _settings(tmp_path_factory.mktemp("scoped"), "full", scenario.first_year)
    source = _SimSource(settings, sec)
    try:
        result = ingest_session(
            settings,
            prices=_NoPrices(),
            filings=source,
            source="edgar",
            clock=lambda: sec.now,
            rebuild_index=True,
        )
    finally:
        source.close()
    assert result.ok, [(r.source, r.status, r.message) for r in result.runs]
    yield settings, sec


def _key(rows: list[dict[str, Any]], columns: tuple[str, ...]) -> list[tuple[Any, ...]]:
    return sorted(tuple(row[c] for c in columns) for row in rows)


def test_the_scoped_build_matches_the_full_build_for_its_cik(
    built: tuple[Settings, _Sec], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, sec = built
    # Only the transport is simulated: `successor_master` builds the adapter it reads.
    monkeypatch.setattr(
        runner, "EdgarFilingSource", lambda settings, clock: _SimSource(settings, sec)
    )
    master, fenced = runner.successor_master(settings, sec.now, [CIK])
    assert fenced == frozenset()
    with open_read_only(settings) as conn:
        stored_ids = [
            row["security_id"]
            for row in securities_as_of(conn, sec.now).to_dicts()
            if row["cik"] == CIK
        ]
        stored_securities = securities_as_of(conn, sec.now, stored_ids).to_dicts()
        stored_listings = listings_as_of(conn, sec.now, stored_ids).to_dicts()
    assert stored_ids, "the full build stored the CIK"
    mine = [row for row in master.securities if row["cik"] == CIK]
    ids = {row["security_id"] for row in mine}
    securities = ("security_id", "known_at")
    listings = ("security_id", "ticker", "exchange", "valid_from", "known_at")
    assert _key(mine, securities) == _key(stored_securities, securities)
    built_listings = [row for row in master.listings if row["security_id"] in ids]
    assert _key(built_listings, listings) == _key(stored_listings, listings)
    # No other issuer's rows enter the scoped build (benchmarks aside).
    assert {row["cik"] for row in master.securities} <= {CIK} | {
        row["cik"] for row in master.securities if row.get("benchmark", False)
    }
