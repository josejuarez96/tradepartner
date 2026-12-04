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


def test_a_held_lock_refuses_an_overlapping_pass_and_changes_nothing(tmp_path: Path) -> None:
    import fcntl

    root, dest = _tree(tmp_path)
    dest.mkdir(parents=True)
    with (dest / ".lock").open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        with pytest.raises(OSError, match="busy"):
            rb.backup_records(root, SOURCES, dest, now=NOW, lock_timeout=0)
    assert not (dest / "manifest.json").exists() and not (dest / "files").exists()
    assert rb.backup_records(root, SOURCES, dest, now=NOW, lock_timeout=0).ok  # lock released


def test_a_torn_last_line_is_not_copied_and_a_later_truncation_is_not_refused(
    tmp_path: Path,
) -> None:
    root, dest = _tree(tmp_path)
    log = root / "exploration_log.jsonl"
    log.write_text('{"d":1}\n{"d":2')  # a torn append
    rb.backup_records(root, SOURCES, dest, now=NOW)
    assert (dest / "files/exploration_log.jsonl").read_text() == '{"d":1}\n'
    log.write_text('{"d":1}\n{"d":2}\n')  # the append completes
    res = rb.backup_records(root, SOURCES, dest, now=NOW)
    assert res.ok and (dest / "files/exploration_log.jsonl").read_text() == '{"d":1}\n{"d":2}\n'


def test_a_source_that_contains_the_backup_is_refused(tmp_path: Path) -> None:
    root, _ = _tree(tmp_path)
    with pytest.raises(ValueError, match="backup"):
        rb.backup_records(root, ["."], root / "backups" / "records", now=NOW)
    with pytest.raises(ValueError, match="backup"):
        rb.backup_records(root, ["discovery"], root / "discovery" / "bak", now=NOW)


def test_mirror_copies_every_file_type_replaces_changes_and_keeps_vanished(tmp_path: Path) -> None:
    root, dest = _tree(tmp_path)
    (root / "picks" / "fast").mkdir(parents=True)
    f = root / "picks" / "fast" / "final.csv"
    f.write_text("a\n")
    res = rb.backup_records(root, SOURCES, dest, now=NOW, mirror=["picks"])
    assert "picks/fast/final.csv" in res.copied and res.ok
    f.write_text("b\n")
    rb.backup_records(root, SOURCES, dest, now=NOW, mirror=["picks"])
    assert (dest / "files/picks/fast/final.csv").read_text() == "b\n"
    f.unlink()
    res = rb.backup_records(root, SOURCES, dest, now=NOW, mirror=["picks"])
    assert res.ok and (dest / "files/picks/fast/final.csv").read_text() == "b\n"


def test_mirror_skips_links_and_secrets_refuses_sealed_changes_and_bad_paths(
    tmp_path: Path,
) -> None:
    root, dest = _tree(tmp_path)
    arch = root / "picks" / "fast" / "archive" / "run-1"
    arch.mkdir(parents=True)
    (arch / "manifest.json").write_text('{"sealed": true}')
    live = root / "picks" / "fast" / "archive" / "run-2"  # no manifest yet: not sealed
    live.mkdir()
    (live / "pack.csv").write_text("partial")
    (root / "secret.txt").write_text("KEY=1")
    (root / "picks" / "fast" / "link.txt").symlink_to(root / "secret.txt")
    (root / "picks" / "fast" / ".env.local").write_text("KEY=2")
    res = rb.backup_records(root, SOURCES, dest, now=NOW, mirror=["picks"])
    assert res.ok and not (dest / "files/picks/fast/link.txt").exists()
    assert res.skipped == ("picks/fast/archive/run-2",)
    assert not (dest / "files/picks/fast/archive/run-2/pack.csv").exists()
    (live / "pack.csv").write_text("changed while unsealed")  # no refusal before the seal
    (live / "manifest.json").write_text('{"m": 1')  # truncated: not a seal
    res = rb.backup_records(root, SOURCES, dest, now=NOW, mirror=["picks"])
    assert res.ok and not (dest / "files/picks/fast/archive/run-2/manifest.json").exists()
    (live / "manifest.json").write_text('{"m": 1}')
    assert rb.backup_records(root, SOURCES, dest, now=NOW, mirror=["picks"]).ok
    assert (
        dest / "files/picks/fast/archive/run-2/pack.csv"
    ).read_text() == "changed while unsealed"
    assert not (dest / "files/picks/fast/.env.local").exists()
    (arch / "manifest.json").write_text("edited")
    res = rb.backup_records(root, SOURCES, dest, now=NOW, mirror=["picks"])
    assert (
        not res.ok
        and (dest / "files/picks/fast/archive/run-1/manifest.json").read_text()
        == '{"sealed": true}'
    )
    (arch / "manifest.json").unlink()
    assert not rb.backup_records(root, SOURCES, dest, now=NOW, mirror=["picks"]).ok
    with pytest.raises(ValueError, match="inside the store folder"):
        rb.backup_records(root, SOURCES, dest, now=NOW, mirror=["../.."])
