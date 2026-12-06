"""SHA-256 file digest helper (issue #3596).

Consolidates the duplicated file hashing functions across the codebase.
Streaming 1 MiB chunks to handle large files without loading them fully into memory.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

_CHUNK_SIZE = 1 << 20  # 1 MiB


def file_sha256(path: Path) -> str:
    """Return the SHA-256 hex digest of the file's contents, streaming in 1 MiB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()
