"""Best-effort, store-free job heartbeats and operator stack dumps."""

from __future__ import annotations

import faulthandler
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Self

from tradepartner.config import Settings

_STACK_FILE: IO[str] | None = None


def data_dir(settings: Settings) -> Path:
    """Use the configured store's parent as the operator data directory."""
    return Path(settings.store.path).parent


def register_stack_dump(settings: Settings) -> bool:
    """Install the SIGUSR1 stack dump; True when this call installed it."""
    global _STACK_FILE
    if not hasattr(signal, "SIGUSR1") or _STACK_FILE is not None:
        return False
    try:
        folder = data_dir(settings) / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        handle = (folder / f"stack-{os.getpid()}.txt").open("a", encoding="utf-8")
        faulthandler.register(signal.SIGUSR1, file=handle, all_threads=True)
        _STACK_FILE = handle
        return True
    except OSError as exc:
        print(f"stack dump unavailable: {exc}", file=sys.stderr)
        return False


def unregister_stack_dump() -> None:
    """Remove the handler and close its file; an empty stack file is deleted."""
    global _STACK_FILE
    handle, _STACK_FILE = _STACK_FILE, None
    if handle is None:
        return
    with suppress(OSError, ValueError):
        faulthandler.unregister(signal.SIGUSR1)
        # A late `jobs --stack` must not kill the process: ignore the signal from here on.
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)
    with suppress(OSError):
        name = handle.name
        handle.close()
        if os.path.getsize(name) == 0:
            os.unlink(name)


class Progress:
    """Throttle atomic JSON heartbeats; failures never interrupt the job."""

    def __init__(self, job: str, settings: Settings) -> None:
        self.path = data_dir(settings) / "progress" / f"{job}.json"
        self.interval = settings.progress.interval_seconds
        self.started_at = datetime.now(UTC)
        self._t0 = time.monotonic()
        self._last = float("-inf")
        self._warned = False
        self._phase = "starting"
        self._done = 0
        self._total: int | None = None
        self._status = "running"
        self._owns_stack = False
        self._settings = settings

    def __enter__(self) -> Self:
        self._owns_stack = register_stack_dump(self._settings)
        self._write(force=True)
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._status = (
            "failed"
            if exc_type is not None
            else ("complete" if self._status == "running" else self._status)
        )
        self._write(force=True)
        if self._owns_stack:
            unregister_stack_dump()
            self._owns_stack = False

    def fail(self) -> None:
        """Record a returned job failure when the job did not raise."""
        self._status = "failed"

    def phase(self, name: str, done: int = 0, total: int | None = None) -> None:
        """Name the current coarse work phase, and write it now: the last
        throttled tick of the phase before is otherwise lost (#4016). The
        counts restart (or start at `done` of `total`), so a new phase never
        shows the old one's totals."""
        self._phase = name
        self._done = done
        self._total = total
        self._write(force=True)

    def tick(self, done: int, total: int | None = None) -> None:
        """Update work counts, writing at most once per configured interval."""
        self._done = done
        self._total = total
        self._write()

    def _write(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last < self.interval:
            return
        elapsed = max(now - self._t0, 0.001)
        rate = self._done / elapsed
        eta = ((self._total - self._done) / rate) if self._total is not None and rate > 0 else None
        payload = {
            "pid": os.getpid(),
            "started_at": self.started_at.isoformat(),
            "updated_at": datetime.now(UTC).isoformat(),
            "phase": self._phase,
            "done": self._done,
            "total": self._total,
            "rate": rate,
            "eta": eta,
            "status": self._status,
            "stack_dump": _STACK_FILE is not None,
        }
        temp: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, suffix=".tmp", delete=False
            ) as handle:
                temp = handle.name
                json.dump(payload, handle)
            os.replace(temp, self.path)
            self._last = now
        except OSError as error:
            if not self._warned:
                print(f"progress heartbeat unavailable: {error}", file=sys.stderr)
                self._warned = True
        finally:
            if temp is not None:
                with suppress(OSError):
                    Path(temp).unlink(missing_ok=True)


def read_jobs(settings: Settings) -> list[tuple[str, dict[str, object], bool]]:
    """Read existing heartbeat files without opening the store."""
    jobs = []
    for path in sorted((data_dir(settings) / "progress").glob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(row, dict):
                continue
            updated = datetime.fromisoformat(str(row["updated_at"]))
            stale = (
                datetime.now(UTC) - updated
            ).total_seconds() > 3 * settings.progress.interval_seconds
            jobs.append((path.stem, row, stale))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return jobs


def same_process(pid: int, started_at: object) -> bool:
    """Reject a progress file if its PID has since been reused."""
    if pid <= 0:
        return False
    try:
        output = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, check=True
        ).stdout.strip()
        launched = datetime.strptime(output, "%a %b %d %H:%M:%S %Y").astimezone(UTC)
        recorded = datetime.fromisoformat(str(started_at))
        return launched <= recorded + timedelta(seconds=2)
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False


class StackRequestError(Exception):
    """A `jobs --stack` request that must not signal; `usage` marks a bad request."""

    def __init__(self, message: str, *, usage: bool) -> None:
        super().__init__(message)
        self.usage = usage


def request_stack(settings: Settings, pid: int) -> str:
    """Signal a running job that has a progress file and a handler; return its new stack text."""
    if not hasattr(signal, "SIGUSR1"):
        raise StackRequestError("stack dumps require SIGUSR1", usage=True)
    matches = [
        row
        for _, row, _ in read_jobs(settings)
        if row.get("pid") == pid and row.get("status") == "running"
    ]
    if not matches:
        raise StackRequestError(f"no running progress file for pid {pid}", usage=True)
    if matches[0].get("stack_dump") is not True:
        raise StackRequestError(f"pid {pid} has no stack dump handler installed", usage=True)
    if not same_process(pid, matches[0].get("started_at")):
        raise StackRequestError(f"progress file does not identify pid {pid}", usage=True)
    path = data_dir(settings) / "logs" / f"stack-{pid}.txt"
    before = path.stat().st_size if path.exists() else 0
    try:
        os.kill(pid, signal.SIGUSR1)
    except OSError as exc:
        raise StackRequestError(f"cannot signal pid {pid}: {exc}", usage=False) from None
    for _ in range(20):
        if path.exists() and path.stat().st_size > before:
            return path.read_text(encoding="utf-8")[before:]
        time.sleep(0.1)
    raise StackRequestError(f"no new stack dump for pid {pid}", usage=False)
