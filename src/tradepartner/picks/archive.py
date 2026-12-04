"""Decision archive for one desk run (#3832): everything the analyst and skeptic were shown.

`desk_run.sh` calls `begin` before the first agent, then `seal` on exit. The run folder
`<picks dir>/archive/<run_id>/` is created once and never overwritten: a second `begin` or
`seal` for the same run id refuses. `seal` copies the run's files, copies every file the
agents `Read` (content-addressed by sha256 under `sources/`, never an `.env*` file) and writes
`manifest.json` with the sha256 of everything. No environment values are read or stored.
The pure parts (transcript parsing, manifest building) take plain values; only `seal`,
`begin` and `store_stamp` touch the filesystem or the store.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MANIFEST = "manifest.json"
SOURCE_DIRS = ("data", "docs")  # agent reads outside these (after symlinks) are never copied
MAX_SOURCE_BYTES = 64 * 1024 * 1024  # a larger "filing" is noted in the manifest, not copied
_RUN_FILES = (  # (role, key in `files`, archive name)
    ("pack_csv", "pack", "pack.csv"),
    ("pack_summary", "pack_md", "pack.md"),
    ("analyst_notes", "analyst_notes", "analyst-notes.md"),
    ("draft", "draft", "draft.csv"),
    ("skeptic_output", "skeptic_out", "skeptic-out.md"),
    ("skeptic_file", "skeptic", "skeptic.csv"),
    ("final", "final", "final.csv"),
    ("untraded", "untraded", "untraded.csv"),
    ("journal", "journal", "journal.md"),
    ("analyst_prompt", "analyst_prompt", "prompts/desk-analyst.md"),
    ("skeptic_prompt", "skeptic_prompt", "prompts/desk-skeptic.md"),
)
_TRANSCRIPTS = (
    ("analyst_transcript", "analyst.stream.jsonl"),
    ("skeptic_transcript", "skeptic.stream.jsonl"),
)


class ArchiveError(Exception):
    """The archive cannot be written (an existing run folder, an unreadable transcript)."""


def sha256_file(path: Path) -> str:
    """Hex sha256 of a file's bytes, read in chunks."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _events(text: str) -> Iterable[dict[str, Any]]:
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            yield ev


def extract_result(transcript: str) -> str:
    """The agent's final text: the `result` of the last `result` event of a stream-json run."""
    out: str | None = None
    for ev in _events(transcript):
        if ev.get("type") == "result" and isinstance(ev.get("result"), str):
            out = ev["result"]
    if out is None:
        raise ArchiveError("the transcript has no result event")
    return out


def result_usage(transcript: str) -> dict[str, Any] | None:
    """Usage on the final result event, when the agent produced one."""
    result = next(
        (ev for ev in reversed(list(_events(transcript))) if ev.get("type") == "result"), None
    )
    if result is None:
        return None
    return {key: result.get(key) for key in ("total_cost_usd", "duration_ms", "num_turns", "usage")}


def read_paths(transcript: str) -> list[str]:
    """Paths the agent opened with the Read tool, in first-use order, no repeats. A read counts
    only when its tool_result arrived without an error: a denied, missing or unanswered
    (run cut short) read is not evidence the agent saw the file."""
    asked: dict[str, str] = {}  # tool_use id -> path
    answered: set[str] = set()
    for ev in _events(transcript):
        msg = ev.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if ev.get("type") == "assistant" and kind == "tool_use" and block.get("name") == "Read":
                inp = block.get("input")
                path = inp.get("file_path") if isinstance(inp, dict) else None
                if isinstance(path, str) and path and isinstance(block.get("id"), str):
                    asked.setdefault(block["id"], path)
            elif kind == "tool_result" and not block.get("is_error"):
                answered.add(str(block.get("tool_use_id")))
    return list(dict.fromkeys(p for i, p in asked.items() if i in answered))


def read_rules(root: Path, records: Path, pack: Path) -> str:
    """Allow desk reads of docs, this run's inputs, and earlier journals."""
    dirs = [root / "docs", records / "journal"]
    real = records.resolve()
    home = Path.home().resolve()
    if (
        real == Path(real.anchor)
        or home.is_relative_to(real)
        or root.resolve().is_relative_to(real)
    ):
        raise ArchiveError(
            f"records folder {real} is the filesystem root, the home folder, the checkout or a "
            "parent of one: the agents would read keys and tokens; use a dedicated folder"
        )
    files = [
        pack,
        pack.with_suffix(".md"),
        pack.with_name(pack.name.replace(".pack.csv", ".draft.csv")),
        pack.with_name(pack.name.replace(".pack.csv", ".analyst-notes.md")),
    ]
    paths = [*(f"{d.resolve()}/**" for d in dirs), *(str(f.resolve()) for f in files)]
    return " ".join(f"{t}(/{p})" for p in paths for t in ("Read", "Grep", "Glob"))


def under_allowed_roots(path: Path, roots: Iterable[Path]) -> bool:
    """True when `path`, with symlinks and `..` resolved, lies inside one of `roots`."""
    try:
        real = path.resolve(strict=True)
    except OSError:
        return False
    return any(real.is_relative_to(r.resolve()) for r in roots)


def is_secret_path(path: Path) -> bool:
    """An `.env*` file, or anything inside an `.env*` directory: never copied."""
    return any(part.startswith(".env") for part in path.parts)


def build_manifest(
    *,
    run_id: str,
    book: str,
    list_date: str,
    model: str,
    prompt_versions: Mapping[str, str],
    store: Mapping[str, Any],
    as_of: str,
    sealed_at: datetime,
    status: str,
    files: Mapping[str, Mapping[str, Any]],
    data_use: str = "own",
) -> dict[str, Any]:
    """The manifest dict. `files` maps an archive-relative path to its role, sha256 and size
    (sources also carry the path the agent read and which agents read it)."""
    if sealed_at.tzinfo is None:
        raise ArchiveError("sealed_at must be tz-aware")
    if data_use != "own" and not re.fullmatch(r"research_only:[A-Za-z0-9_.-]+", data_use):
        raise ArchiveError("data_use must be own or research_only:<vendor>")
    return {
        "run_id": run_id,
        "book": book,
        "list_date": list_date,
        "model": model,
        "prompt_versions": dict(prompt_versions),
        "store": dict(store),
        "as_of": as_of,
        "sealed_at": sealed_at.astimezone(UTC).isoformat(),
        "status": status,
        "data_use": data_use,
        "memory_sha256": None,
        "files": {k: dict(v) for k, v in sorted(files.items())},
    }


def manifest_hash(manifest_path: Path) -> str:
    """sha256 of the manifest file (what a ledger row would point at)."""
    return sha256_file(manifest_path)


def store_stamp(store_path: str, cutoff: datetime | None = None) -> dict[str, Any]:
    """Store path and the latest `known_at` of the price table at or before `cutoff` (the
    moment the pack was cut, so later ingests are not stamped in), read-only; None when absent."""
    stamp: dict[str, Any] = {
        "path": store_path,
        "last_ingest": None,
        "cutoff": cutoff.astimezone(UTC).isoformat() if cutoff else None,
    }
    if not Path(store_path).exists():
        return stamp
    try:
        import duckdb

        with duckdb.connect(store_path, read_only=True) as conn:
            row = conn.execute(
                "SELECT max(known_at) FROM prices_daily WHERE known_at <= ?",
                [cutoff or datetime.now(UTC)],
            ).fetchone()
        if row and row[0] is not None:
            stamp["last_ingest"] = row[0].astimezone(UTC).isoformat()
    except Exception as err:  # the archive must not fail a run over a stamp
        stamp["last_ingest_error"] = type(err).__name__
    return stamp


def begin(run_dir: Path) -> None:
    """Create the run folder; refuses if it already exists (never overwrites a run)."""
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise ArchiveError(
            f"archive {run_dir} already exists; a run is never overwritten"
        ) from None


def _put(src: Path, run_dir: Path, rel: str) -> None:
    dest = run_dir / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as r, dest.open("xb") as w:  # "x": never replace a file
        shutil.copyfileobj(r, w)
    dest.chmod(0o444)


def seal(
    run_dir: Path,
    *,
    root: Path,
    files: Mapping[str, Path],
    meta: Mapping[str, Any],
    sealed_at: datetime,
    status: str,
) -> Path:
    """Copy the run's files and read sources into `run_dir`, write `manifest.json`, return it.

    `files` maps the keys of `_RUN_FILES` to paths (absent or missing ones are skipped: a
    failed run keeps what it had). `meta` holds the manifest's identity fields. The two
    transcripts are expected already in `run_dir` (the shell tees them there)."""
    manifest_path = run_dir / MANIFEST
    if not run_dir.is_dir():
        raise ArchiveError(f"no archive folder {run_dir}; call begin first")
    if manifest_path.exists():
        raise ArchiveError(f"{manifest_path} exists; a sealed run is never overwritten")
    entries: dict[str, dict[str, Any]] = {}
    for role, key, rel in _RUN_FILES:
        src = files.get(key)
        if src is not None and src.is_file():
            _put(src, run_dir, rel)
            entries[rel] = {
                "role": role,
                "sha256": sha256_file(run_dir / rel),
                "bytes": (run_dir / rel).stat().st_size,
            }
    readers: dict[str, list[str]] = {}
    agents: dict[str, dict[str, Any]] = {}
    for role, rel in _TRANSCRIPTS:
        t = run_dir / rel
        if not t.is_file():
            continue
        entries[rel] = {"role": role, "sha256": sha256_file(t), "bytes": t.stat().st_size}
        t.chmod(0o444)
        transcript = t.read_text(encoding="utf-8", errors="replace")
        usage = result_usage(transcript)
        if usage is not None:
            agents[role.split("_")[0]] = usage
        for p in read_paths(transcript):
            readers.setdefault(p, []).append(role.split("_")[0])
    skipped: list[dict[str, str]] = []
    for original, who in readers.items():
        path = Path(original) if Path(original).is_absolute() else root / original
        try:
            real = path.resolve()
            if is_secret_path(path) or is_secret_path(real) or is_secret_path(Path(original)):
                skipped.append({"read": original, "why": "secret path, never copied"})
                continue
            if not under_allowed_roots(path, [root / d for d in SOURCE_DIRS]):
                skipped.append({"read": original, "why": "outside the allowed source folders"})
                continue
            if not real.is_file():
                skipped.append({"read": original, "why": "not a readable file"})
                continue
            if real.stat().st_size > MAX_SOURCE_BYTES:
                skipped.append({"read": original, "why": "over the size cap"})
                continue
            path = real
            digest = sha256_file(path)
            rel = f"sources/{digest}{path.suffix.lower()[:12]}"
            if rel not in entries:
                _put(path, run_dir, rel)
            e = entries.setdefault(
                rel,
                {
                    "role": "source",
                    "sha256": digest,
                    "bytes": path.stat().st_size,
                    "read_as": [],
                    "read_by": [],
                },
            )
            e["read_as"].append(original)
            e["read_by"] = sorted(set(e["read_by"]) | set(who))
        except OSError as err:
            skipped.append({"read": original, "why": f"unreadable: {type(err).__name__}"})
    manifest = build_manifest(
        run_id=str(meta["run_id"]),
        book=str(meta["book"]),
        list_date=str(meta["list_date"]),
        model=str(meta["model"]),
        prompt_versions=meta["prompt_versions"],
        store=meta["store"],
        as_of=str(meta["as_of"]),
        sealed_at=sealed_at,
        status=status,
        files=entries,
        data_use=str(meta.get("data_use", "own")),
    )
    manifest["sources_not_copied"] = skipped
    manifest["agents"] = agents
    memory_path = meta.get("memory_path")
    if memory_path is not None:
        memory = Path(str(memory_path))
        if not memory.is_file():
            raise ArchiveError(f"research memory {memory} is missing at seal")
        manifest["memory_sha256"] = sha256_file(memory)
    with manifest_path.open("x", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
        f.write("\n")
    manifest_path.chmod(0o444)
    # Folders last, deepest first, so the files cannot be deleted or swapped by accident.
    # This guards against accidents, not tampering: the owner can chmod it back.
    for d in sorted((p for p in run_dir.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)):
        d.chmod(0o555)
    run_dir.chmod(0o555)
    return manifest_path


def main(argv: list[str]) -> int:
    """Shell entry: `begin DIR` | `result FILE` | `seal DIR ROOT STATUS` (identity and file
    paths for `seal` arrive as one JSON object on stdin, never as environment values)."""
    try:
        if argv[:1] == ["begin"] and len(argv) == 2:
            begin(Path(argv[1]))
        elif argv[:1] == ["read-rules"] and len(argv) == 4:
            sys.stdout.write(read_rules(Path(argv[1]), Path(argv[2]), Path(argv[3])))
        elif argv[:1] == ["result"] and len(argv) == 2:
            sys.stdout.write(extract_result(Path(argv[1]).read_text(encoding="utf-8")))
        elif argv[:1] == ["seal"] and len(argv) == 4:
            spec = json.load(sys.stdin)
            meta = dict(spec["meta"])
            cutoff = spec["meta"].get("cutoff")
            try:
                from tradepartner.config import get_settings

                meta["store"] = store_stamp(
                    get_settings().store.path, datetime.fromisoformat(cutoff) if cutoff else None
                )
            except Exception as err:  # a stamp failure must not cost the run its manifest
                meta["store"] = {"path": None, "last_ingest": None, "error": type(err).__name__}
            out = seal(
                Path(argv[1]),
                root=Path(argv[2]),
                files={k: Path(v) for k, v in spec["files"].items()},
                meta=meta,
                sealed_at=datetime.now(UTC),
                status=argv[3],
            )
            print(f"archive sealed: {out} sha256 {manifest_hash(out)}")
        else:
            print("usage: archive begin DIR | result FILE | seal DIR ROOT STATUS", file=sys.stderr)
            return 2
    except ArchiveError as err:
        print(f"archive: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
