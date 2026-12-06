"""Tests for lazy empyrical import (issue #3593)."""

from __future__ import annotations

import subprocess
import sys


def test_cli_import_does_not_load_empyrical() -> None:
    """Importing tradepartner.cli must not load empyrical or scipy.stats at startup."""
    code = """
import sys
import tradepartner.cli  # noqa: F401

# Check that empyrical and scipy.stats are not loaded
assert "empyrical" not in sys.modules, f"empyrical was loaded: {sys.modules['empyrical']}"
assert "scipy.stats" not in sys.modules, f"scipy.stats was loaded: {sys.modules['scipy.stats']}"
print("OK: empyrical and scipy.stats not loaded")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"Subprocess failed with return code {result.returncode}\n"
            f"stdout: {result.stdout}\n"
            f"stderr: {result.stderr}"
        )
    assert "OK: empyrical and scipy.stats not loaded" in result.stdout
