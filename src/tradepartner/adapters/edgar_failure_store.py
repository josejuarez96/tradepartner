"""Failed filings store (T11h).

Persistence for `failed_filings.json`: load, save, lock, and the pure
`accepted`/`quarantined` predicates. `EdgarFilingSource` keeps the run
tallies and the merge logic; this module owns only the on-disk format and
the cache.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from tradepartner.adapters import edgar_raw


def _message_hash(message: str) -> str:
    """The `failed_filings.json` key `accepted` is bound to (with the error
    class): the SHA-256 of the raw, unredacted message."""
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


class FailedFilingsStore:
    """On-disk store for `failed_filings.json`.

    The file format is:
        {"version": int, "entries": {accession: {...}}}

    A missing file, a version mismatch, or a non-object payload yields an
    empty store. Anything that does not decode raises `ValueError` naming the
    path with "fix it by hand".
    """

    def __init__(
        self,
        cache_dir: Path,
        *,
        version: Callable[[], int],
    ) -> None:
        self._cache_dir = cache_dir
        self._version = version
        self.cache: dict[str, dict[str, Any]] | None = None

    def path(self) -> Path:
        return self._cache_dir / "failed_filings.json"

    def load(self) -> dict[str, dict[str, Any]]:
        """The failure store. Absent, or another version (the documented way
        to retry everything): empty. Anything else that does not load raises,
        naming the file: the owner edits it by hand, and a typo must never
        silently lift every quarantine and `accepted` flag, nor be overwritten
        by the next commit (#275)."""
        path = self.path()
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"{path} does not load ({type(exc).__name__}); fix it by hand"
            ) from exc
        if not isinstance(data, dict):
            raise ValueError(f"{path} is not a JSON object; fix it by hand")
        if data.get("version") != self._version():
            return {}
        entries = data.get("entries")
        if not isinstance(entries, dict) or not all(isinstance(v, dict) for v in entries.values()):
            raise ValueError(f"{path} has malformed entries; fix it by hand")
        return entries

    def save(self, entries: Mapping[str, dict[str, Any]]) -> None:
        data = {"version": self._version(), "entries": dict(entries)}
        edgar_raw.write_atomic(self.path(), json.dumps(data).encode("utf-8"))
        self.cache = dict(entries)

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """An advisory lock around `failed_filings.json`'s read-merge-write."""
        lock_path = self.path().with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def entries(self) -> dict[str, dict[str, Any]]:
        """Lazy load into `cache` and return it. Second call returns the
        cached dict without re-reading the file."""
        if self.cache is None:
            self.cache = self.load()
        return self.cache

    def accepted(self, accession: str, error_class: str, message_hash: str) -> bool:
        """Whether this run's failure of `accession` is `accepted`: only when
        its stored entry is accepted for this same error class and message
        hash (fail closed: a different failure is judged again)."""
        entry = self.entries().get(accession)
        return (
            entry is not None
            and bool(entry.get("accepted", False))
            and entry.get("error_class") == error_class
            and entry.get("message_hash") == message_hash
        )

    def quarantined(self, accession: str, max_failures: int) -> bool:
        """Whether `accession` failed identically on `max_failures`
        consecutive counted days: no further request until its
        `failed_filings.json` entry is deleted by hand or the version
        changes. `accepted` does not lift a quarantine, only
        `check_failures`'s thresholds."""
        entry = self.entries().get(accession)
        if entry is None or entry.get("kind") in ("collision", "transient"):
            # a collision counts toward the pair rule only; an SEC 5xx (#3814) is
            # SEC's outage, not the document's fault: asked again each run
            return False
        return bool(entry["count"] >= max_failures)
