"""Best-effort, store-free job heartbeats and operator stack dumps."""

from __future__ import annotations

import faulthandler
import json
import os
import resource
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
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


@contextmanager
def stack_dump(settings: Settings) -> Iterator[None]:
    """The SIGUSR1 stack dump for the block (#4074): installed on entry unless
    already installed, removed on exit only if this call installed it."""
    owns = register_stack_dump(settings)
    try:
        yield
    finally:
        if owns:
            unregister_stack_dump()


def peak_rss_bytes() -> int:
    """This process's peak resident set size in bytes (`getrusage`, one syscall)."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def directory_bytes(paths: Sequence[Path]) -> int:
    """Total size of the regular files under `paths` (files or directories); a path
    that is missing, or a file that vanishes mid-scan, counts as zero."""
    total = 0
    stack = list(paths)
    while stack:
        path = stack.pop()
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except NotADirectoryError:
            with suppress(OSError):
                total += path.stat().st_size
        except OSError:
            continue
    return total


@dataclass
class PhaseResources:
    """One phase's resource marks: peak RSS when it ended, how far the peak rose
    during it, the largest temp size sampled, and its wall seconds."""

    name: str
    peak_rss_bytes: int = 0
    rss_growth_bytes: int = 0
    temp_bytes_max: int = 0
    seconds: float = 0.0


@dataclass
class HoldStats:
    """Connection holds of one kind (`read` or `write`): count, longest, total seconds."""

    count: int = 0
    max_seconds: float = 0.0
    total_seconds: float = 0.0


class ResourceProbe:
    """Peak RSS, connection holds and temp bytes per phase (data-processing v2, DP3).

    Off the hot path: a phase boundary costs one `getrusage` call and one scan of the
    temp directory (a few dozen files), a hold costs two clock reads. Nothing is
    sampled on a timer and nothing here touches the store. `fields()` is the clause
    text a run row's message carries (`peak_rss_bytes: N; ...`), `parse_fields()`
    reads it back. The temp scan sees only what is on disk at a boundary or a hold's
    end, so a spill file deleted before then is missed: callers who need the true
    maximum sample at their own boundaries via `sample_temp()`.
    """

    def __init__(
        self,
        temp_paths: Sequence[Path] = (),
        *,
        clock: Callable[[], float] = time.monotonic,
        rss: Callable[[], int] = peak_rss_bytes,
    ) -> None:
        self._temp_paths = tuple(temp_paths)
        self._clock = clock
        self._rss = rss
        self.phases: list[PhaseResources] = []
        self.holds: dict[str, HoldStats] = {}
        self.temp_bytes_max = 0
        self._open: PhaseResources | None = None
        self._open_at = 0.0
        self._open_rss = 0

    def sample_temp(self) -> int:
        """Scan the temp paths now; keep the largest size seen. Returns this scan's size."""
        if not self._temp_paths:
            return 0
        size = directory_bytes(self._temp_paths)
        self.temp_bytes_max = max(self.temp_bytes_max, size)
        if self._open is not None:
            self._open.temp_bytes_max = max(self._open.temp_bytes_max, size)
        return size

    def mark(self, phase: str | None) -> None:
        """Close the open phase (if any) and open `phase`; `None` only closes."""
        now = self._clock()
        rss = self._rss()
        if self._open is not None:
            self.sample_temp()
            self._open.peak_rss_bytes = rss
            self._open.rss_growth_bytes = max(rss - self._open_rss, 0)
            self._open.seconds = now - self._open_at
            self._open = None
        if phase is not None:
            self._open = PhaseResources(phase)
            self.phases.append(self._open)
            self._open_at = now
            self._open_rss = rss

    def finish(self) -> None:
        """Close the open phase."""
        self.mark(None)

    @contextmanager
    def hold(self, kind: str) -> Iterator[None]:
        """Time one connection hold (`read` or `write`) and sample the temp size at its end."""
        started = self._clock()
        try:
            yield
        finally:
            self.record_hold(kind, self._clock() - started)

    def record_hold(self, kind: str, seconds: float) -> None:
        """Add one finished `kind` hold of `seconds`, and sample the temp size."""
        stats = self.holds.setdefault(kind, HoldStats())
        stats.count += 1
        stats.total_seconds += seconds
        stats.max_seconds = max(stats.max_seconds, seconds)
        self.sample_temp()

    def wrap_connection(self, factory: Callable[..., object], kind: str) -> Callable[..., object]:
        """`factory` (a context-manager connection opener such as `open_for_write`) with
        every `with` block timed as a `kind` hold."""

        def timed(*args: object, **kwargs: object) -> object:
            return _TimedHold(self, kind, factory(*args, **kwargs))

        return timed

    def fields(self) -> str:
        """The run row's clauses: peak RSS, the longest write and read holds, temp bytes."""
        self.sample_temp()
        write = self.holds.get("write", HoldStats()).max_seconds
        read = self.holds.get("read", HoldStats()).max_seconds
        return (
            f"peak_rss_bytes: {self._rss()}; write_hold_max_s: {write:.3f}; "
            f"read_hold_max_s: {read:.3f}; temp_bytes: {self.temp_bytes_max}"
        )

    def phase_table(self) -> list[dict[str, object]]:
        """Per-phase marks as plain dicts, for a report or a JSON file."""
        return [
            {
                "phase": p.name,
                "peak_rss_bytes": p.peak_rss_bytes,
                "rss_growth_bytes": p.rss_growth_bytes,
                "temp_bytes_max": p.temp_bytes_max,
                "seconds": round(p.seconds, 3),
            }
            for p in self.phases
        ]


class _TimedHold:
    """A context manager that times the `with` block of the one it wraps."""

    def __init__(self, probe: ResourceProbe, kind: str, inner: object) -> None:
        self._probe = probe
        self._kind = kind
        self._inner = inner
        self._started = 0.0

    def __enter__(self) -> object:
        entered = self._inner.__enter__()  # type: ignore[attr-defined]
        self._started = self._probe._clock()
        return entered

    def __exit__(self, *exc: object) -> object:
        try:
            return self._inner.__exit__(*exc)  # type: ignore[attr-defined]
        finally:
            self._probe.record_hold(self._kind, self._probe._clock() - self._started)


def parse_fields(message: str) -> dict[str, float]:
    """The numeric `name: value` clauses of a run-row message (those `fields()` writes)."""
    out: dict[str, float] = {}
    for clause in message.split(";"):
        name, sep, value = clause.partition(":")
        if not sep:
            continue
        with suppress(ValueError):
            out[name.strip()] = float(value)
    return out


class Progress:
    """Throttle atomic JSON heartbeats; failures never interrupt the job."""

    def __init__(self, job: str, settings: Settings, probe: ResourceProbe | None = None) -> None:
        self.probe = probe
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
        if self.probe is not None:
            self.probe.finish()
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
        if self.probe is not None:
            self.probe.mark(name)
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
