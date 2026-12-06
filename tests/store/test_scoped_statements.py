"""Scoped statements staleness (#4221): tag appends and CIKs with no companyfacts member.

A change that only appends tags to a fact's list makes a statements unit stale only
when its CIK's company facts carry an appended tag; a CIK the cached zip has no member
for has nothing to derive. Both leave the whole-stage rule for every other change.
"""

from __future__ import annotations

import json
import zipfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from tradepartner import ingest_units
from tradepartner.config import Settings
from tradepartner.store import schema, work_units
from tradepartner.store.build_fingerprint import prior_statement_digests, stage_rules_digest
from tradepartner.store.work_units import (
    CikInputs,
    IndexSignal,
    ScanClock,
    UnitRow,
)

NOW = datetime(2026, 12, 6, 15, tzinfo=UTC)
DEBT = "us-gaap:LongTermDebtAndCapitalLeaseObligations"
CAPEX = "us-gaap:PaymentsToAcquireProductiveAssets"
#: The `statements` digest of the store before #4134 appended the two tags above.
PRE_4134_DIGEST = "640341c6108d5795"


def _cut(settings: Settings, **drop: str) -> Settings:
    tags = {n: [t for t in v if t != drop.get(n)] for n, v in settings.edgar.statement_tags.items()}
    return settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"statement_tags": tags})}
    )


def test_the_earlier_generation_digest_is_the_lists_without_the_appended_tags() -> None:
    settings = Settings()
    prior = prior_statement_digests(settings)
    cut = _cut(settings, long_term_debt=DEBT, capex=CAPEX)
    assert prior == {stage_rules_digest(cut, "statements"): frozenset({DEBT, CAPEX})}
    assert PRE_4134_DIGEST in prior  # the digest the production ledger holds
    assert stage_rules_digest(settings, "statements") not in prior


def test_a_list_that_does_not_end_with_the_appends_is_whole_stage() -> None:
    settings = Settings()
    tags = {n: list(v) for n, v in settings.edgar.statement_tags.items()}
    tags["capex"] = [CAPEX, *tags["capex"][:-1]]  # reordered: not an append
    other = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"statement_tags": tags})}
    )
    assert prior_statement_digests(other) == {}
    tags = {n: list(v) for n, v in settings.edgar.statement_tags.items()}
    del tags["capex"]
    gone = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"statement_tags": tags})}
    )
    assert prior_statement_digests(gone) == {}


def _zip(path: Path, members: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, body in members.items():
            archive.writestr(name, body)
    return path


def test_zip_carriers_names_tag_holders_and_every_cik_the_zip_cannot_clear(tmp_path: Path) -> None:
    path = _zip(
        tmp_path / "companyfacts.zip",
        {
            "CIK0000000001.json": '{"facts":{"us-gaap":{"PaymentsToAcquireProductiveAssets":{}}}}',
            "CIK0000000002.json": '{"facts":{"us-gaap":{"Revenues":{}}}}',
            "CIK0000000003.json": "{}",
            "CIK0000000005.json": '{"facts":{"us-gaap":{"Revenues":{}}}}',
        },
    )
    built = work_units.zip_built_at(path)
    assert built is not None
    ciks = ["0000000001", "0000000002", "0000000003", "0000000004", "0000000005"]
    late = {"0000000005": built + timedelta(days=1)}  # a filing the zip does not hold
    found = work_units.zip_carriers(path, ciks, [DEBT, CAPEX], late)
    # 1 holds a tag; 3 is an empty member and 4 has none (the API is asked); 5 trails.
    assert found == {"0000000001", "0000000003", "0000000004", "0000000005"}
    assert work_units.zip_carriers(path, ["0000000002"], [CAPEX], {}) == frozenset()
    assert work_units.zip_carriers(tmp_path / "missing.zip", ciks, [CAPEX], {}) is None


def test_a_statement_cache_is_empty_only_when_absent_or_without_records(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    assert work_units.statement_cache_empty(path)
    path.write_text('{"records": [], "conflicts": []}')
    assert work_units.statement_cache_empty(path)
    path.write_text('{"records": [{"x": 1}], "conflicts": []}')
    assert not work_units.statement_cache_empty(path)
    path.write_text("not json")
    assert not work_units.statement_cache_empty(path)


def test_a_cik_is_absent_only_when_the_zip_is_the_source_and_clears_it(tmp_path: Path) -> None:
    zip_path = _zip(tmp_path / "bulk" / "companyfacts.zip", {"CIK0000000001.json": "{}"})
    built = work_units.zip_built_at(zip_path)
    assert built is not None
    members = work_units.zip_members(zip_path)
    caches = {c: tmp_path / f"{c}.json" for c in ("0000000002", "0000000003", "0000000004")}
    caches["0000000004"].write_text('{"records": [{"x": 1}], "conflicts": []}')
    before, after = built - timedelta(days=1), built + timedelta(days=1)
    signals = {
        "0000000001": IndexSignal("m", 1, 1, 0, before),  # has a member
        "0000000002": IndexSignal("m", 1, 1, 0, before),  # absent: closed
        "0000000003": IndexSignal("m", 1, 1, 0, after),  # filed after the zip
        "0000000004": IndexSignal("m", 1, 1, 0, before),  # its cache holds records
    }

    class Source:
        _cache = tmp_path
        _reuse_cached = True

    def asked() -> frozenset[str]:
        return ingest_units.companyfacts_absent(
            Source(), members, signals, lambda cik: caches[cik], list(signals)
        )

    assert asked() == {"0000000002"}
    Source._reuse_cached = False  # an API-backed run: the zip proves nothing
    assert asked() == frozenset()


def _row(key: str, **update: object) -> UnitRow:
    base = UnitRow("statements", key, "i" * 16, PRE_4134_DIGEST, "done", 3, "r", NOW)
    return replace(base, **update)  # type: ignore[arg-type]


def test_only_real_done_units_without_an_appended_tag_are_equivalent() -> None:
    rows = {
        "0000000001": _row("0000000001"),  # carries a tag: stays stale
        "0000000002": _row("0000000002"),  # carries none: counted current
        "0000000003": _row("0000000003", input_digest=work_units.UNKNOWN_DIGEST),
        "0000000004": _row("0000000004", input_digest=work_units.RETRY_DIGEST),
        "0000000005": _row("0000000005", status="failed"),
        "0000000006": _row("0000000006", rules_digest="x" * 16),  # another change: whole-stage
    }
    prior = {PRE_4134_DIGEST: frozenset({DEBT})}
    asked: list[list[str]] = []

    def carriers(keys: object, tags: object) -> frozenset[str]:
        asked.append(sorted(keys))  # type: ignore[call-overload]
        return frozenset({"0000000001"})

    found = work_units.rules_equivalent(rows, prior, carriers)  # type: ignore[arg-type]
    assert found == {"0000000002": PRE_4134_DIGEST}
    assert asked == [["0000000001", "0000000002"]]  # sentinels and failed rows never read
    assert work_units.rules_equivalent(rows, prior, lambda k, t: None) == {}  # unreadable zip


def test_equivalent_units_classify_current_and_relabel_moves_only_matching_rows() -> None:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    digest = "i" * 16
    work_units.record_units(
        conn, [_row("0000000001"), _row("0000000002"), _row("0000000003", rules_digest="x" * 16)]
    )
    keys = {"0000000001": digest, "0000000002": digest, "0000000003": digest}
    today = "t" * 16
    plain = work_units.stale_units(conn, "statements", keys, today, NOW)
    scoped = work_units.stale_units(conn, "statements", keys, today, NOW, ["0000000002"])
    assert plain == set(keys)
    assert scoped == {"0000000001", "0000000003"}
    moves = {"0000000002": PRE_4134_DIGEST, "0000000003": PRE_4134_DIGEST}
    work_units.relabel_rules(conn, "statements", moves, today)
    rows = work_units.read_units(conn, "statements")
    assert rows["0000000002"].rules_digest == today
    assert rows["0000000003"].rules_digest == "x" * 16  # no longer at the digest it was moved from
    assert work_units.stale_units(conn, "statements", keys, today, NOW) == {
        "0000000001",
        "0000000003",
    }


_SIGNAL = IndexSignal("m" * 32, 2, 3, 0, datetime(2026, 3, 11, 3, tzinfo=UTC))


def _statements(tmp_path: Path, **inputs: object) -> str:
    cache = tmp_path / "statements.json"
    cache.write_text("{}")
    given = CikInputs(caches={"statements": cache}, **inputs)  # type: ignore[arg-type]
    out = work_units.input_digests(
        {"0000000001": _SIGNAL}, {"0000000001": given}, ScanClock(NOW, None)
    )
    return out["statements"]["0000000001"]


def test_an_absent_cik_digest_ignores_its_caches_and_moves_when_the_zip_gains_it(
    tmp_path: Path,
) -> None:
    present = _statements(tmp_path)
    absent = _statements(tmp_path, zip_absent=True)
    assert present != absent  # a later zip that carries the CIK makes the unit stale again
    (tmp_path / "statements.json").write_text('{"changed": true}')
    assert _statements(tmp_path, zip_absent=True) == absent  # no cache read: stable once closed
    assert _statements(tmp_path) != present


def test_the_zip_build_time_is_sec_s_not_the_download_time(tmp_path: Path) -> None:
    path = _zip(tmp_path / "companyfacts.zip", {"CIK0000000001.json": '{"facts":{}}'})
    stat = path.stat()
    sidecar = tmp_path / "companyfacts.zip.validators.json"
    sidecar.write_text(
        json.dumps(
            {
                "last_modified": "Sat, 05 Dec 2026 02:00:00 GMT",
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
            }
        )
    )
    built = work_units.zip_built_at(path)
    assert built is not None
    # a filing accepted after SEC's build but before the download is not in the zip
    accepted = datetime(2026, 12, 5, 12, tzinfo=UTC)
    assert built < accepted < datetime.fromtimestamp(stat.st_mtime, UTC)
    found = work_units.zip_carriers(path, ["0000000001"], [CAPEX], {"0000000001": accepted})
    assert found == {"0000000001"}


def test_closing_several_chunks_survives_its_own_run_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each chunk writes a run row, which moves the store version; the next chunk must
    take that as its baseline, not stop as if another writer had moved the store."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from tradepartner import ingest_maintain as maintain
    from tradepartner.store.db import open_for_write, open_read_only

    settings = Settings()
    store = settings.store.model_copy(update={"path": str(tmp_path / "s.duckdb")})
    settings = settings.model_copy(update={"store": store})
    with open_for_write(settings) as conn:
        schema.init_schema(conn)
        version = maintain.store_version(conn)
    monkeypatch.setattr(maintain, "CLOSE_CHUNK_UNITS", 2)
    keys = [f"{n:010d}" for n in range(1, 6)]
    found = maintain.Scan(
        ScanClock(NOW, None),
        frozenset(keys),
        {"statements": {k: "d" * 16 for k in keys}},
        {},
        {},
        frozenset(keys),
    )
    run = SimpleNamespace(
        probe=SimpleNamespace(hold=lambda _name: nullcontext()),
        progress=SimpleNamespace(phase=lambda *a, **k: None, tick=lambda *a, **k: None),
        wait_turn=lambda resume="": None,
        echo=lambda _text: None,
    )
    result = maintain.MaintainResult("ok")
    stop = maintain._apply_scoped(
        settings,
        SimpleNamespace(),
        lambda: NOW,
        run,
        found,
        version,
        result,  # type: ignore[arg-type]
    )
    assert stop is None
    with open_read_only(settings) as conn:
        assert set(work_units.read_units(conn, "statements")) == set(keys)
