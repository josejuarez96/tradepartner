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

Only whole lines are copied (a torn last line waits for its newline), so a half-written
append is never frozen into the copy. The whole read/check/write pass holds an exclusive
lock on `<dest>/.lock`, so an overlapping run waits (or, past `lock_timeout`, fails as busy)
instead of truncating or overwriting a newer copy. A source that contains the backup folder
is refused, so the backup can never copy itself.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

MANIFEST = "manifest.json"
LOCK = ".lock"
LOCK_TIMEOUT_SECONDS = 120.0
SEALED = "archive"  # <mirrored folder>/archive/<run>/ is write-once once it holds manifest.json


@dataclass(frozen=True)
class RecordsBackup:
    """What one backup pass did: paths relative to the store folder."""

    copied: tuple[str, ...]
    unchanged: int
    refused: tuple[str, ...]
    manifest_written: bool
    skipped: tuple[str, ...] = ()  # unsealed run folders left for a later pass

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


@contextmanager
def _locked(dest: Path, timeout: float) -> Iterator[None]:
    dest.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with (dest / LOCK).open("a") as fh:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise OSError(f"records backup busy: {dest / LOCK} is held") from None
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _whole_lines(data: bytes) -> bytes:
    """`data` up to and including its last newline (a torn last line is left out)."""
    return data[: data.rfind(b"\n") + 1]


def _sources(root: Path, sources: Sequence[str], dest: Path) -> list[Path]:
    found: set[Path] = set()
    dest_real = dest.resolve()
    for name in sources:
        p = root / name
        if p.is_dir() and (p.resolve() == dest_real or p.resolve() in dest_real.parents):
            raise ValueError(f"source {name!r} contains the backup folder {dest}")
        if p.is_dir():
            found.update(f for f in p.rglob("*.jsonl") if f.is_file())
        elif p.is_file():
            found.add(p)
    return sorted(found)


def _readable_manifest(path: Path) -> bool:
    """True when the run's manifest.json exists and parses as a JSON object (a half-written
    one is not a seal)."""
    try:
        return isinstance(json.loads(path.read_bytes()), dict)
    except (OSError, ValueError):
        return False


def _run_folder(rel: str) -> str | None:
    """`.../archive/<run>` for a file inside a desk archive run folder, else None."""
    parts = Path(rel).parts
    if SEALED in parts:
        i = parts.index(SEALED)
        if len(parts) > i + 2:
            return "/".join(parts[: i + 2])
    return None


def _mirror_sources(root: Path, sources: Sequence[str], dest: Path) -> list[Path]:
    found: set[Path] = set()
    dest_real = dest.resolve()
    for name in sources:
        p = root / name
        if ".." in Path(name).parts or Path(name).is_absolute():
            raise ValueError(f"mirror source {name!r} must stay inside the store folder")
        if p.is_dir() and (p.resolve() == dest_real or p.resolve() in dest_real.parents):
            raise ValueError(f"source {name!r} contains the backup folder {dest}")
        if p.is_dir():
            found.update(
                f
                for f in p.rglob("*")
                if f.is_file()
                and not f.is_symlink()  # a link could point at a secret
                and f.suffix not in (".partial", ".lock", ".tmp")
                and not any(part.startswith(".env") for part in f.relative_to(root).parts)
            )
    return sorted(found)


def read_manifest(dest: Path) -> dict[str, dict[str, object]]:
    """The manifest's file table (empty when there is none yet)."""
    path = dest / MANIFEST
    if not path.is_file():
        return {}
    files = json.loads(path.read_text(encoding="utf-8")).get("files", {})
    return {str(k): dict(v) for k, v in files.items()}


def backup_records(
    root: Path,
    sources: Sequence[str],
    dest: Path,
    *,
    now: datetime,
    lock_timeout: float = LOCK_TIMEOUT_SECONDS,
    mirror: Sequence[str] = (),
) -> RecordsBackup:
    """Mirror the `*.jsonl` files under `sources` (relative to `root`) into `dest`.

    `mirror` names folders whose files of every type are copied whole (the desk's sealed
    archives, final pick files, journals and drafts, which are not append-only ledgers): a
    changed file is replaced by its new bytes, and a file that later vanishes keeps its copy.

    Holds the destination lock for the whole pass; raises OSError when it stays held past
    `lock_timeout` seconds."""
    if now.tzinfo is None:
        raise ValueError("now must be tz-aware")
    found = _sources(root, sources, dest)
    taken = set(found)
    mirrored = [p for p in _mirror_sources(root, mirror, dest) if p not in taken]
    with _locked(dest, lock_timeout):
        return _backup_locked(root, found, dest, now, mirrored)


def _backup_locked(
    root: Path, found: list[Path], dest: Path, now: datetime, mirrored: list[Path] | None = None
) -> RecordsBackup:
    previous = read_manifest(dest)
    table: dict[str, dict[str, object]] = {}
    copied: list[str] = []
    refused: list[str] = []
    unchanged = 0
    seen: set[str] = set()
    for src in found:
        rel = src.relative_to(root).as_posix()
        seen.add(rel)
        data = _whole_lines(src.read_bytes())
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
    skipped: list[str] = []
    for src in mirrored or []:
        rel = src.relative_to(root).as_posix()
        run = _run_folder(rel)
        if run is not None and not (
            _readable_manifest(root / run / MANIFEST) or f"{run}/{MANIFEST}" in previous
        ):
            if run not in skipped:
                skipped.append(run)  # a run still in flight, or one that never sealed
            continue
        seen.add(rel)
        try:
            data = src.read_bytes()
        except FileNotFoundError:  # vanished since the walk: its copy stays
            if rel in previous:
                table[rel] = previous[rel]
            continue
        target = dest / "files" / rel
        old = target.read_bytes() if target.is_file() else None
        if old is not None and old != data and run is not None:
            refused.append(f"{rel}: a sealed archive file changed (kept the copy)")
            table[rel] = {"bytes": len(old), "sha256": _digest(old), "mirror": True}
        elif old != data:
            _write_atomic(target, data)
            copied.append(rel)
            table[rel] = {"bytes": len(data), "sha256": _digest(data), "mirror": True}
        else:
            unchanged += 1
            table[rel] = {"bytes": len(data), "sha256": _digest(data), "mirror": True}
    for rel in sorted(set(previous) - seen):
        if previous[rel].get("mirror"):
            table[rel] = previous[rel]  # a mirrored file that vanished keeps its copy
            if _run_folder(rel) is not None:
                refused.append(f"{rel}: sealed archive file is gone (kept the copy)")
            continue
        refused.append(f"{rel}: source file is gone (kept the copy)")
        table[rel] = previous[rel]
    manifest_written = False
    if table != previous:
        body = {"written_at": now.isoformat(), "files": dict(sorted(table.items()))}
        _write_atomic(dest / MANIFEST, (json.dumps(body, indent=1) + "\n").encode("utf-8"))
        manifest_written = True
    return RecordsBackup(tuple(copied), unchanged, tuple(refused), manifest_written, tuple(skipped))
