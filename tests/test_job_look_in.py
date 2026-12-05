"""Operator look-in for long running jobs."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tradepartner.cli import make_app
from tradepartner.config import Settings
from tradepartner.progress import Progress


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        store={"path": str(tmp_path / "data" / "store.duckdb")},
        progress={"interval_seconds": 1},
    )


def test_progress_updates_and_records_end(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    path = tmp_path / "data" / "progress" / "edgar_seed.json"
    with Progress("edgar_seed", settings) as progress:
        progress.phase("chunk 2026Q4")
        progress.tick(2, 4)
        during = json.loads(path.read_text())
        assert during["phase"] == "chunk 2026Q4"
        assert during["done"] == 0  # the tick is throttled
    ended = json.loads(path.read_text())
    assert ended["status"] == "complete"
    assert ended["done"] == 2
    assert not list(path.parent.glob("*.tmp"))


def test_jobs_marks_stale_file(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    folder = tmp_path / "data" / "progress"
    folder.mkdir(parents=True)
    (folder / "edgar_seed.json").write_text(
        json.dumps(
            {
                "pid": 123,
                "phase": "chunk 2026Q4",
                "done": 1,
                "total": 4,
                "rate": 0.5,
                "eta": 6,
                "updated_at": (datetime.now(UTC) - timedelta(seconds=4)).isoformat(),
                "status": "running",
                "started_at": datetime.now(UTC).isoformat(),
            }
        )
    )
    result = CliRunner().invoke(make_app(settings=lambda: settings), ["jobs"])
    assert result.exit_code == 0
    assert "stale" in result.output
    assert "chunk 2026Q4" in result.output


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="SIGUSR1 unavailable")
def test_jobs_refuses_pid_without_progress_file(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        make_app(settings=lambda: _settings(tmp_path)), ["jobs", "--stack", str(os.getpid())]
    )
    assert result.exit_code != 0
    assert "no running progress file" in result.output


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="SIGUSR1 unavailable")
def test_sigusr1_dumps_sleeping_cli_stack(tmp_path: Path) -> None:
    code = """
import time
from pathlib import Path
from tradepartner import cli
from tradepartner.config import Settings
cli.get_settings = lambda: Settings(
    _env_file=None,
    store={"path": str(Path(__import__('sys').argv[1]) / 'data' / 'store.duckdb')},
)
def sleeping_command():
    from tradepartner.progress import Progress
    if __import__('sys').argv[2] == 'plain':
        Path(__import__('sys').argv[1], 'ready').touch()
        time.sleep(1)
        return
    with Progress('t', cli.get_settings()):
        Path(__import__('sys').argv[1], 'ready').touch()
        time.sleep(10 if __import__('sys').argv[2] == 'hold' else 1)
cli.make_app = lambda: sleeping_command
cli.main()
"""
    child = subprocess.Popen([sys.executable, "-c", code, str(tmp_path), "hold"])
    try:
        ready = tmp_path / "ready"
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.05)
        assert ready.exists()
        os.kill(child.pid, signal.SIGUSR1)
        stack = tmp_path / "data" / "logs" / f"stack-{child.pid}.txt"
        for _ in range(100):
            if stack.exists() and "sleeping_command" in stack.read_text():
                break
            time.sleep(0.05)
        assert "sleeping_command" in stack.read_text()
    finally:
        child.terminate()
        child.wait(timeout=5)


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="SIGUSR1 unavailable")
def test_jobs_refuses_stack_without_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tradepartner.progress.register_stack_dump", lambda _settings: False)
    settings = _settings(tmp_path)
    with Progress("edgar_seed", settings):  # no stack dump registered in this process
        result = CliRunner().invoke(
            make_app(settings=lambda: settings), ["jobs", "--stack", str(os.getpid())]
        )
    assert result.exit_code != 0
    assert "no stack dump handler" in result.output


def _run_child(tmp_path: Path, mode: str) -> int:
    code = _CHILD
    child = subprocess.run([sys.executable, "-c", code, str(tmp_path), mode], timeout=30)
    return child.returncode


_CHILD = """
import sys, time
from pathlib import Path
from tradepartner import cli
from tradepartner.config import Settings
cli.get_settings = lambda: Settings(
    _env_file=None,
    store={"path": str(Path(sys.argv[1]) / 'data' / 'store.duckdb')},
)
def command():
    from tradepartner.progress import Progress
    if sys.argv[2] == 'progress':
        with Progress('t', cli.get_settings()):
            pass
cli.make_app = lambda: command
cli.main()
"""


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="SIGUSR1 unavailable")
def test_a_command_without_progress_leaves_no_stack_file(tmp_path: Path) -> None:
    assert _run_child(tmp_path, "plain") == 0
    assert not list((tmp_path / "data").glob("logs/stack-*.txt"))


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="SIGUSR1 unavailable")
def test_a_progress_job_removes_its_empty_stack_file_on_clean_exit(tmp_path: Path) -> None:
    assert _run_child(tmp_path, "progress") == 0
    assert not list((tmp_path / "data").glob("logs/stack-*.txt"))


def test_phase_writes_at_once_and_restarts_the_counts(tmp_path: Path) -> None:
    """A phase change is never throttled away, so the last tick of the phase
    before it is not lost and a new phase starts from zero (#4016)."""
    settings = Settings(
        _env_file=None,
        store={"path": str(tmp_path / "data" / "store.duckdb")},
        progress={"interval_seconds": 3600},
    )
    with Progress("job", settings) as progress:
        progress.phase("one")
        progress.tick(5, 5)
        progress.phase("two")
        row = json.loads(progress.path.read_text(encoding="utf-8"))
    assert (row["phase"], row["done"], row["total"]) == ("two", 0, None)


def test_phase_can_start_with_counts(tmp_path: Path) -> None:
    """A loop's opening counts are written with its phase, not throttled (#4016)."""
    settings = Settings(
        _env_file=None,
        store={"path": str(tmp_path / "data" / "store.duckdb")},
        progress={"interval_seconds": 3600},
    )
    with Progress("job", settings) as progress:
        progress.phase("chunk", 3, 10)
        row = json.loads(progress.path.read_text(encoding="utf-8"))
    assert (row["done"], row["total"]) == (3, 10)
