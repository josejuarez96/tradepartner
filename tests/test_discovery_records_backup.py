"""The JSONL records backup (#3809): copy, manifest with sha256, append-only, idempotent."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tradepartner.discovery import records_backup as rb

NOW = datetime(2026, 12, 4, 23, 15, tzinfo=UTC)


def _tree(tmp_path: Path) -> tuple[Path, Path]:
    root, dest = tmp_path / "store", tmp_path / "bak"
    (root / "data" / "picks" / "fast").mkdir(parents=True)
    (root / "discovery").mkdir()
    (root / "data" / "picks" / "ledger.jsonl").write_text('{"a":1}\n')
    (root / "data" / "picks" / "fast" / "guard.jsonl").write_text('{"b":1}\n')
    (root / "discovery" / "findings.jsonl").write_text('{"c":1}\n')
    (root / "exploration_log.jsonl").write_text('{"d":1}\n')
    (root / "data" / "picks" / "list.csv").write_text("not a record\n")
    return root, dest


SOURCES = ["data/picks", "discovery", "exploration_log.jsonl"]


def test_every_jsonl_is_copied_with_a_manifest_and_sha256(tmp_path: Path) -> None:
    root, dest = _tree(tmp_path)
    res = rb.backup_records(root, SOURCES, dest, now=NOW)
    assert res.ok and res.files == 4 and res.manifest_written
    manifest = json.loads((dest / "manifest.json").read_text())
    want = hashlib.sha256(b'{"c":1}\n').hexdigest()
    assert manifest["files"]["discovery/findings.jsonl"] == {"bytes": 8, "sha256": want}
    assert (dest / "files" / "data/picks/fast/guard.jsonl").read_bytes() == b'{"b":1}\n'
    assert not (dest / "files" / "data/picks/list.csv").exists()


def test_a_rerun_writes_nothing_new(tmp_path: Path) -> None:
    root, dest = _tree(tmp_path)
    rb.backup_records(root, SOURCES, dest, now=NOW)
    paths = [p for p in dest.rglob("*") if p.is_file()]
    for p in paths:
        os.utime(p, ns=(1, 1))
    res = rb.backup_records(root, SOURCES, dest, now=NOW.replace(hour=23, minute=59))
    assert res.copied == () and res.unchanged == 4 and not res.manifest_written
    assert all(p.stat().st_mtime_ns == 1 for p in paths)


def test_an_append_is_copied_and_only_that_file(tmp_path: Path) -> None:
    root, dest = _tree(tmp_path)
    rb.backup_records(root, SOURCES, dest, now=NOW)
    with (root / "discovery" / "findings.jsonl").open("a") as fh:
        fh.write('{"c":2}\n')
    res = rb.backup_records(root, SOURCES, dest, now=NOW)
    assert res.copied == ("discovery/findings.jsonl",) and res.ok and res.manifest_written
    assert (dest / "files/discovery/findings.jsonl").read_text() == '{"c":1}\n{"c":2}\n'


def test_an_edited_or_truncated_source_is_refused_and_the_copy_kept(tmp_path: Path) -> None:
    root, dest = _tree(tmp_path)
    rb.backup_records(root, SOURCES, dest, now=NOW)
    (root / "discovery" / "findings.jsonl").write_text('{"c":9}\n')  # same length, edited
    (root / "exploration_log.jsonl").write_text("")  # truncated
    res = rb.backup_records(root, SOURCES, dest, now=NOW)
    assert not res.ok and len(res.refused) == 2
    assert (dest / "files/discovery/findings.jsonl").read_text() == '{"c":1}\n'
    assert (dest / "files/exploration_log.jsonl").read_text() == '{"d":1}\n'


def test_a_vanished_source_is_reported_not_dropped(tmp_path: Path) -> None:
    root, dest = _tree(tmp_path)
    rb.backup_records(root, SOURCES, dest, now=NOW)
    (root / "discovery" / "findings.jsonl").unlink()
    res = rb.backup_records(root, SOURCES, dest, now=NOW)
    assert not res.ok and "gone" in res.refused[0]
    assert "discovery/findings.jsonl" in rb.read_manifest(dest)


def test_a_naive_clock_is_refused(tmp_path: Path) -> None:
    root, dest = _tree(tmp_path)
    with pytest.raises(ValueError):
        rb.backup_records(root, SOURCES, dest, now=datetime(2026, 12, 4))  # noqa: DTZ001
