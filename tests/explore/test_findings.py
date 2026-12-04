"""Every answered look writes exactly one finding row (#3784 PR 2)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from tradepartner.cli import make_app
from tradepartner.discovery.records import derive_status, findings_path, verified_rows
from tradepartner.explore.log import log_path, read_log
from tradepartner.explore.runner import run_file

from .test_explore import ALL_OTHER, BELOW, NOW, REG, _file_store, _q, _settings


def test_one_look_gives_exactly_one_finding_pass_or_null(tmp_path: Path) -> None:
    db = _file_store(tmp_path)
    s = _settings(path=str(db))
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(BELOW, ALL_OTHER))
    run_file(q, s, NOW, None)
    run_file(q, s, NOW, 5.0)  # a different spec: a second look
    rows = verified_rows(findings_path(db))
    assert [r["id"] for r in rows] == ["f-1", "f-2"]
    assert [r["look_ids"] for r in rows] == [["look-1"], ["look-2"]]
    log = read_log(log_path(db))
    results = {r["look_id"]: r for r in log if r["kind"] == "result"}
    for r in rows:
        look = results[r["look_ids"][0]]  # type: ignore[index]
        interesting = look["label"] == "interesting"
        assert (r["kind"] == "effect") == interesting
        assert r["kind"] in ("effect", "null")
        assert r["target"] == "return" and r["engine"] == "explore"
        assert r["known_at"] == look["at"] and r["spec_sha256"]
        assert derive_status(rows, str(r["id"])) == ("lead" if interesting else "null")
    assert rows[1]["looks_in_question"] == 2 and rows[1]["looks_total"] == 2


def test_a_look_that_raised_has_a_plan_but_no_finding(tmp_path: Path) -> None:
    db = tmp_path / "data" / "nope.duckdb"
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(BELOW))
    with pytest.raises(Exception):  # noqa: B017
        run_file(q, _settings(path=str(db)), NOW, None)
    assert not findings_path(db).exists()


def test_a_broken_chain_refuses_the_next_look_and_the_list(tmp_path: Path) -> None:
    db = _file_store(tmp_path)
    s = _settings(path=str(db))
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(BELOW, ALL_OTHER))
    run_file(q, s, NOW, None)
    path = findings_path(db)
    path.write_text(path.read_text().replace('"null"', '"effect"').replace("did not", "did"))
    with pytest.raises(Exception, match="chain"):
        run_file(q, s, NOW, 5.0)
    out = CliRunner().invoke(
        make_app(settings=lambda: s, clock=lambda: NOW), ["discovery", "findings"]
    )
    assert out.exit_code == 1 and "chain" in out.output


def test_discovery_findings_lists_status(tmp_path: Path) -> None:
    db = _file_store(tmp_path)
    s = _settings(path=str(db))
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(BELOW, ALL_OTHER))
    run_file(q, s, NOW, None)
    out = CliRunner().invoke(
        make_app(settings=lambda: s, clock=lambda: NOW), ["discovery", "findings"]
    )
    assert out.exit_code == 0, out.output
    assert out.output.startswith("1 finding(s); chain verified") and "f-1" in out.output


def test_broken_register_costs_no_look_and_a_missing_finding_is_backfilled(
    tmp_path: Path,
) -> None:
    db = _file_store(tmp_path)
    s = _settings(path=str(db))
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(BELOW, ALL_OTHER))
    run_file(q, s, NOW, None)
    path = findings_path(db)
    good = path.read_text()
    path.write_text(good.replace("read as: too few", "read as: not too few"))
    before = len(read_log(log_path(db)))
    with pytest.raises(Exception, match="chain"):
        run_file(q, s, NOW, 5.0)
    assert len(read_log(log_path(db))) == before  # no plan row was spent
    path.unlink()  # the look is answered, its finding is missing
    run_file(q, s, NOW, 5.0)
    assert [r["look_ids"] for r in verified_rows(path)] == [["look-1"], ["look-2"]]


def test_a_look_a_concurrent_run_already_recorded_is_skipped_not_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.explore import runner

    db = _file_store(tmp_path)
    s = _settings(path=str(db))
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(BELOW, ALL_OTHER))
    run_file(q, s, NOW, None)
    path = findings_path(db)
    real = runner.verified_rows
    seen = {"n": 0}

    def stale(p: Path) -> list[dict[str, object]]:
        seen["n"] += 1
        return [] if seen["n"] == 1 else real(p)  # our pre-read missed the rival's row

    monkeypatch.setattr(runner, "verified_rows", stale)
    runner._backfill_findings(log_path(db), s)  # must not raise "already has a finding"
    monkeypatch.undo()
    assert [r["look_ids"] for r in verified_rows(path)] == [["look-1"]]
