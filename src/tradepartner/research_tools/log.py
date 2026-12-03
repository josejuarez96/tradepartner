"""The append-only research log: one JSON line per call (what an analyst read)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tradepartner.config import Settings

LOG_NAME = "research_calls.jsonl"


def log_path(settings: Settings) -> Path:
    """The log sits beside the store file (the store's data folder)."""
    return Path(settings.store.path).parent / LOG_NAME


def append(
    path: Path,
    *,
    command: str,
    args: Mapping[str, Any],
    run_id: str | None,
    status: int,
    text: str,
    now: datetime | None = None,
) -> None:
    """Append one line: UTC time, command, arguments, HTTP status (0 = no response),
    byte count and sha256 of the returned text. Opened append-only; never rewrites."""
    encoded = text.encode()
    line = json.dumps(
        {
            "at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
            "command": command,
            "args": dict(args),
            "run_id": run_id,
            "status": status,
            "bytes": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
        },
        sort_keys=True,
        default=str,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, (line + "\n").encode())
    finally:
        os.close(fd)


def append_quietly(path: Path, **fields: Any) -> None:
    """`append`, but an unwritable log never fails the read (a record, not a gate)."""
    with contextlib.suppress(OSError):
        append(path, **fields)
