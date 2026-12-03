"""Backup of the append-only JSONL records (#3784 section 5, "losing the record").

`data/` is gitignored and `store/backup.py` copies only the DuckDB file, so the pick books'
and the discovery engine's JSONL records had no copy. `backup_records` mirrors every
`*.jsonl` under the named sources of the store's folder into a backup folder, with one
manifest (`manifest.json`: path, bytes, sha256 per file).

Append-only is enforced, not assumed: a copy is only ever replaced by a longer file that
starts with exactly the bytes already copied (an append). A source that is shorter, or whose
earlier bytes differ (an edit or a truncation), is refused and its copy left as it was, so a
damaged record can never overwrite the one good copy. A file in the manifest whose source
has vanished is also reported. Idempotent: an unchanged file is not rewritten, and the
manifest is rewritten only when its file list changes, so a rerun writes nothing.
Writes go to a temporary name, are fsynced, verified by SHA-256, then renamed.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

MANIFEST = "manifest.json"


@dataclass(frozen=True)
class RecordsBackup:
    """What one backup pass did: paths relative to the store folder."""

    copied: tuple[str, ...]
    unchanged: int
    refused: tuple[str, ...]
    manifest_written: bool

    @property
    def ok(self) -> bool:
        """True when nothing was refused or missing."""
        return not self.refused

    @property
    def files(self) -> int:
        """Files now held in the backup."""
        return len(self.copied) + self.unchanged


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".partial")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    if _digest(tmp.read_bytes()) != _digest(data):
        tmp.unlink()
        raise OSError(f"copy of {path.name} does not match its source")
    tmp.replace(path)


def _sources(root: Path, sources: Sequence[str]) -> list[Path]:
    found: set[Path] = set()
    for name in sources:
        p = root / name
        if p.is_dir():
            found.update(f for f in p.rglob("*.jsonl") if f.is_file())
        elif p.is_file():
            found.add(p)
    return sorted(found)


def read_manifest(dest: Path) -> dict[str, dict[str, object]]:
    """The manifest's file table (empty when there is none yet)."""
    path = dest / MANIFEST
    if not path.is_file():
        return {}
    files = json.loads(path.read_text(encoding="utf-8")).get("files", {})
    return {str(k): dict(v) for k, v in files.items()}


def backup_records(
    root: Path, sources: Sequence[str], dest: Path, *, now: datetime
) -> RecordsBackup:
    """Mirror the `*.jsonl` files under `sources` (relative to `root`) into `dest`."""
    if now.tzinfo is None:
        raise ValueError("now must be tz-aware")
    previous = read_manifest(dest)
    table: dict[str, dict[str, object]] = {}
    copied: list[str] = []
    refused: list[str] = []
    unchanged = 0
    seen: set[str] = set()
    for src in _sources(root, sources):
        rel = src.relative_to(root).as_posix()
        seen.add(rel)
        data = src.read_bytes()
        target = dest / "files" / rel
        old = target.read_bytes() if target.is_file() else None
        if old is None or (len(data) > len(old) and data.startswith(old)):
            _write_atomic(target, data)
            copied.append(rel)
            table[rel] = {"bytes": len(data), "sha256": _digest(data)}
        elif data == old:
            unchanged += 1
            table[rel] = {"bytes": len(data), "sha256": _digest(data)}
        else:
            refused.append(f"{rel}: source is not an append of its backup (kept the copy)")
            table[rel] = {"bytes": len(old), "sha256": _digest(old)}
    for rel in sorted(set(previous) - seen):
        refused.append(f"{rel}: source file is gone (kept the copy)")
        table[rel] = previous[rel]
    manifest_written = False
    if table != previous:
        body = {"written_at": now.isoformat(), "files": dict(sorted(table.items()))}
        _write_atomic(dest / MANIFEST, (json.dumps(body, indent=1) + "\n").encode("utf-8"))
        manifest_written = True
    return RecordsBackup(tuple(copied), unchanged, tuple(refused), manifest_written)
