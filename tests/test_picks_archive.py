"""Decision archive (#3832): manifest hashes match files, a run is never overwritten,
Read paths come out of a stream-json transcript, and no secret file is copied."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tradepartner.picks import archive as ar


def _stream(reads: list[str], result: str = "final text") -> str:
    ev = [{"type": "system", "subtype": "init"}]
    for p in reads:
        ev.append(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "text", "text": "reading"},
                        {
                            "type": "tool_use",
                            "id": f"id{len(ev)}",
                            "name": "Read",
                            "input": {"file_path": p},
                        },
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {"command": "uv run tradepartner picks pack"},
                        },
                    ]
                },
            }
        )
    answers = [
        {"type": "tool_result", "tool_use_id": f"id{n}", "content": "text"}
        for n in range(1, len(reads) + 1)
    ]
    ev.append({"type": "user", "message": {"content": answers}})
    ev.append({"type": "result", "result": result})
    return "\n".join(json.dumps(e) for e in ev) + "\n"


def test_read_paths_and_result() -> None:
    t = _stream(["/a/f1.txt", "rel/f2.htm", "/a/f1.txt"], "the answer")
    assert ar.read_paths(t) == ["/a/f1.txt", "rel/f2.htm"]
    assert ar.extract_result("garbage\n" + t) == "the answer"
    with pytest.raises(ar.ArchiveError):
        ar.extract_result("not json\n")


def test_manifest_copies_final_agent_usage_and_memory_hash(tmp_path: Path) -> None:
    root, run, files, meta = _fixture(tmp_path)
    for agent, cost in (("analyst", 0.51), ("skeptic", 0.23)):
        (run / f"{agent}.stream.jsonl").write_text(
            json.dumps(
                {
                    "type": "result",
                    "result": "done",
                    "total_cost_usd": cost,
                    "duration_ms": 104000,
                    "num_turns": 23,
                    "usage": {"input_tokens": 12, "output_tokens": 34},
                }
            )
            + "\n"
        )
    m = json.loads(
        ar.seal(
            run,
            root=root,
            files=files,
            meta=meta,
            sealed_at=datetime(2026, 12, 3, tzinfo=UTC),
            status="ok",
        ).read_text()
    )
    assert m["agents"]["analyst"] == {
        "total_cost_usd": 0.51,
        "duration_ms": 104000,
        "num_turns": 23,
        "usage": {"input_tokens": 12, "output_tokens": 34},
    }
    assert m["agents"]["skeptic"]["total_cost_usd"] == 0.23
    assert m["memory_sha256"] is None
    assert m["data_use"] == "own"


def test_manifest_hashes_supplied_research_memory(tmp_path: Path) -> None:
    root, run, files, meta = _fixture(tmp_path)
    memory = tmp_path / "memory.md"
    memory.write_text("dated research memory")
    meta["memory_path"] = str(memory)
    m = json.loads(
        ar.seal(
            run,
            root=root,
            files=files,
            meta=meta,
            sealed_at=datetime(2026, 12, 3, tzinfo=UTC),
            status="ok",
        ).read_text()
    )
    assert m["memory_sha256"] == ar.sha256_file(memory)


def test_manifest_respects_research_only_data_use(tmp_path: Path) -> None:
    root, run, files, meta = _fixture(tmp_path)
    meta["data_use"] = "research_only:sharadar"
    m = json.loads(
        ar.seal(
            run,
            root=root,
            files=files,
            meta=meta,
            sealed_at=datetime(2026, 12, 3, tzinfo=UTC),
            status="ok",
        ).read_text()
    )
    assert m["data_use"] == "research_only:sharadar"


def _fixture(tmp: Path) -> tuple[Path, Path, dict[str, Path], dict[str, object]]:
    root = tmp / "repo"
    (root / "data/filings").mkdir(parents=True)
    filing = root / "data/filings/aapl-10k.txt"
    filing.write_text("risk factors")
    (root / ".env").write_text("SECRET=hunter2")
    run = root / "data/picks/archive/desk-slow-2026-12-03-101010"
    ar.begin(run)
    (run / "analyst.stream.jsonl").write_text(
        _stream(["data/filings/aapl-10k.txt", str(root / ".env"), "/nope/x"])
    )
    (run / "skeptic.stream.jsonl").write_text(_stream([str(filing)]))
    files = {}
    for key in ("pack", "pack_md", "draft", "skeptic", "final", "analyst_notes", "skeptic_out"):
        p = tmp / f"{key}.txt"
        p.write_text(f"content of {key}")
        files[key] = p
    meta = {
        "run_id": run.name,
        "book": "slow",
        "list_date": "2026-12-03",
        "model": "m-1",
        "prompt_versions": {"analyst": "a1", "skeptic": "s1"},
        "store": {"path": "x.duckdb", "last_ingest": "2026-12-02T22:00:00+00:00"},
        "as_of": "2026-12-03",
    }
    return root, run, files, meta


def test_seal_hashes_match_files_and_never_overwrites(tmp_path: Path) -> None:
    root, run, files, meta = _fixture(tmp_path)
    when = datetime(2026, 12, 3, 10, 11, tzinfo=UTC)
    mp = ar.seal(run, root=root, files=files, meta=meta, sealed_at=when, status="ok")
    m = json.loads(mp.read_text())
    assert m["run_id"] == run.name and m["model"] == "m-1" and m["as_of"] == "2026-12-03"
    assert m["store"]["last_ingest"] and m["prompt_versions"]["analyst"] == "a1"
    for rel, e in m["files"].items():
        assert ar.sha256_file(run / rel) == e["sha256"], rel
    assert {"pack.csv", "draft.csv", "final.csv", "skeptic.csv", "analyst.stream.jsonl"} <= set(
        m["files"]
    )
    sources = {e["read_as"][0]: e for e in m["files"].values() if e["role"] == "source"}
    assert len(sources) == 1  # one filing, read twice under two spellings, stored once
    only = next(e for e in m["files"].values() if e["role"] == "source")
    assert sorted(only["read_by"]) == ["analyst", "skeptic"]
    assert (run / f"sources/{only['sha256']}.txt").read_text() == "risk factors"
    why = {s["read"]: s["why"] for s in m["sources_not_copied"]}
    assert "secret" in why[str(root / ".env")] and "/nope/x" in why
    assert all(b"hunter2" not in p.read_bytes() for p in run.rglob("*") if p.is_file())
    with pytest.raises(ar.ArchiveError):  # a second seal
        ar.seal(run, root=root, files=files, meta=meta, sealed_at=when, status="ok")
    with pytest.raises(ar.ArchiveError):  # a second run with the same id
        ar.begin(run)
    assert ar.manifest_hash(mp) == ar.sha256_file(mp)


def test_secret_paths() -> None:
    assert ar.is_secret_path(Path("/r/.env")) and ar.is_secret_path(Path("/r/.env.local"))
    assert ar.is_secret_path(Path("/r/.env/x")) and not ar.is_secret_path(
        Path("/r/environment.txt")
    )


def test_failed_run_still_seals(tmp_path: Path) -> None:
    root, run, files, meta = _fixture(tmp_path)
    mp = ar.seal(
        run,
        root=root,
        files={"pack": files["pack"]},
        meta=meta,
        sealed_at=datetime(2026, 12, 3, tzinfo=UTC),
        status="exit 1",
    )
    m = json.loads(mp.read_text())
    assert m["status"] == "exit 1" and "final.csv" not in m["files"]
    with pytest.raises(ar.ArchiveError):
        ar.build_manifest(
            run_id="r",
            book="slow",
            list_date="d",
            model="m",
            prompt_versions={},
            store={},
            as_of="d",
            sealed_at=datetime(2026, 1, 1),  # noqa: DTZ001
            status="ok",
            files={},
        )


def test_store_stamp_missing_store(tmp_path: Path) -> None:
    st = ar.store_stamp(str(tmp_path / "none.duckdb"))
    assert st["last_ingest"] is None and st["path"].endswith("none.duckdb")


def test_denied_read_and_outside_roots_never_copied(tmp_path: Path) -> None:
    root, run, files, meta = _fixture(tmp_path)
    outside = tmp_path / "hosts.yml"
    outside.write_text("oauth_token: abc")
    (root / "data/link.txt").symlink_to(outside)
    denied = root / "data/filings/denied.txt"
    denied.write_text("denied body")
    ev = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Read",
                        "input": {"file_path": str(denied)},
                    },
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "Read",
                        "input": {"file_path": str(outside)},
                    },
                    {
                        "type": "tool_use",
                        "id": "t3",
                        "name": "Read",
                        "input": {"file_path": str(root / "data/link.txt")},
                    },
                    {
                        "type": "tool_use",
                        "id": "t4",
                        "name": "Read",
                        "input": {"file_path": "data/../../hosts.yml"},
                    },
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "is_error": True,
                        "content": "denied",
                    },
                    {"type": "tool_result", "tool_use_id": "t2", "content": "x"},
                    {"type": "tool_result", "tool_use_id": "t3", "content": "x"},
                    {"type": "tool_result", "tool_use_id": "t4", "content": "x"},
                ]
            },
        },
    ]
    (run / "skeptic.stream.jsonl").write_text("\n".join(json.dumps(e) for e in ev))
    mp = ar.seal(
        run,
        root=root,
        files=files,
        meta=meta,
        sealed_at=datetime(2026, 12, 3, tzinfo=UTC),
        status="ok",
    )
    m = json.loads(mp.read_text())
    assert str(denied) not in {r for e in m["files"].values() for r in e.get("read_as", [])}
    why = {s["read"]: s["why"] for s in m["sources_not_copied"]}
    assert "outside" in why[str(outside)] and "outside" in why[str(root / "data/link.txt")]
    assert "outside" in why["data/../../hosts.yml"] or "not" in why["data/../../hosts.yml"]
    assert all(
        b"oauth_token" not in p.read_bytes() and b"denied body" not in p.read_bytes()
        for p in run.rglob("*")
        if p.is_file()
    )


def test_store_stamp_uses_cutoff(tmp_path: Path) -> None:
    import duckdb

    db = tmp_path / "s.duckdb"
    with duckdb.connect(str(db)) as c:
        c.execute("CREATE TABLE prices_daily (known_at TIMESTAMPTZ)")
        c.execute(
            "INSERT INTO prices_daily VALUES ('2026-12-02 22:00:00+00'), ('2026-12-03 15:00:00+00')"
        )
    cut = datetime(2026, 12, 3, 10, tzinfo=UTC)
    st = ar.store_stamp(str(db), cut)
    assert st["last_ingest"].startswith("2026-12-02T22:00") and st["cutoff"].startswith(
        "2026-12-03T10:00"
    )


def test_store_stamp_back_dated_cutoff(tmp_path: Path) -> None:
    import duckdb

    db = tmp_path / "s.duckdb"
    with duckdb.connect(str(db)) as c:
        c.execute("CREATE TABLE prices_daily (known_at TIMESTAMPTZ)")
        c.execute(
            "INSERT INTO prices_daily VALUES ('2026-11-30 22:00:00+00'), ('2026-12-02 22:00:00+00')"
        )
    st = ar.store_stamp(str(db), datetime(2026, 12, 1, 23, 59, 59, tzinfo=UTC))
    assert st["last_ingest"].startswith("2026-11-30T22:00")


def test_read_without_a_result_is_not_a_read() -> None:
    ev = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "a",
                        "name": "Read",
                        "input": {"file_path": "/x/ok.txt"},
                    },
                    {
                        "type": "tool_use",
                        "id": "b",
                        "name": "Read",
                        "input": {"file_path": "/x/cut.txt"},
                    },
                    {
                        "type": "tool_use",
                        "id": "c",
                        "name": "Read",
                        "input": {"file_path": "/x/bad.txt"},
                    },
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "a", "content": "text"},
                    {"type": "tool_result", "tool_use_id": "c", "is_error": True, "content": "no"},
                ]
            },
        },
    ]
    assert ar.read_paths("\n".join(json.dumps(e) for e in ev)) == ["/x/ok.txt"]


def test_sealed_run_folders_are_read_only(tmp_path: Path) -> None:
    import os
    import stat

    root, run, files, meta = _fixture(tmp_path)
    ar.seal(
        run,
        root=root,
        files=files,
        meta=meta,
        sealed_at=datetime(2026, 12, 3, tzinfo=UTC),
        status="ok",
    )
    try:
        for d in [run, *[p for p in run.rglob("*") if p.is_dir()]]:
            assert not d.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH), d
    finally:  # let pytest clean up
        for d in [run, *[p for p in run.rglob("*") if p.is_dir()]]:
            os.chmod(d, 0o755)


def test_read_rules_cover_run_inputs_docs_and_journals(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    rec = tmp_path / "elsewhere" / "picks"
    rec.mkdir(parents=True)
    pack = rec / "drafts" / "today.run.pack.csv"
    rules = ar.read_rules(root, rec, pack)
    for tool in ("Read", "Grep", "Glob"):
        assert f"{tool}(/{root}/docs/**)" in rules
        assert f"{tool}(/{rec.resolve()}/journal/**)" in rules
        assert f"{tool}(/{pack})" in rules
        assert f"{tool}(/{rec.resolve()}/**)" not in rules
        assert f"{tool}(/{root}/data/**)" not in rules


def test_read_rules_refuse_a_records_folder_that_covers_secrets(tmp_path: Path) -> None:
    root = tmp_path / "home" / "repo"
    root.mkdir(parents=True)
    for bad in (Path("/"), Path.home(), root, root.parent, Path.home().parent):
        with pytest.raises(ar.ArchiveError):
            ar.read_rules(root, bad, bad / "drafts" / "pack.csv")
    rec = tmp_path / "other" / "picks"
    ar.read_rules(root, rec, rec / "drafts" / "pack.csv")  # a dedicated folder is fine
