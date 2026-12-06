"""Pinning test for SHA-256 file helpers (issue #3596).

Every remaining copy must produce the same digest as hashlib.sha256().
The three repair_form4_* copies are deleted by #3540 and are not tested here.
"""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path

import pytest

from tradepartner.research.labeling.job import _file_sha256 as job_file_sha256
from tradepartner.research.labeling.review import _sha256 as review_sha256

# Import all six remaining helpers
from tradepartner.store.archive_cmd import _sha256 as archive_cmd_sha256
from tradepartner.store.raw_archive_migrate import _sha256_file as raw_archive_migrate_sha256_file
from tradepartner.store.research import _sha256_file as research_sha256_file
from tradepartner.store.restamp_precheck import file_sha256 as restamp_precheck_file_sha256


# research._sha256_file takes an extra 'what' argument for error messages
def _research_sha256_file(path: Path) -> str:
    return research_sha256_file(path, "test")


def _write_test_files() -> tuple[Path, Path, Path]:
    """Create three test files: empty, 1 MiB + 1 byte, and 3 bytes."""
    tmpdir = Path(tempfile.mkdtemp())

    empty = tmpdir / "empty.bin"
    empty.write_bytes(b"")

    # 1 MiB + 1 byte crosses the streaming chunk boundary (1 MiB)
    mb_plus_one = tmpdir / "mb_plus_one.bin"
    mb_plus_one.write_bytes(b"x" * (1024 * 1024 + 1))

    three_bytes = tmpdir / "three_bytes.bin"
    three_bytes.write_bytes(b"abc")

    return empty, mb_plus_one, three_bytes


def _expected_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    "helper_name,helper_func",
    [
        ("archive_cmd._sha256", archive_cmd_sha256),
        ("raw_archive_migrate._sha256_file", raw_archive_migrate_sha256_file),
        ("restamp_precheck.file_sha256", restamp_precheck_file_sha256),
        ("research._sha256_file", _research_sha256_file),
        ("review._sha256", review_sha256),
        ("job._file_sha256", job_file_sha256),
    ],
)
def test_every_copy_matches_hashlib(helper_name: str, helper_func) -> None:
    """Each helper must equal hashlib.sha256(data).hexdigest() on three test files."""
    empty, mb_plus_one, three_bytes = _write_test_files()

    for path in (empty, mb_plus_one, three_bytes):
        expected = _expected_digest(path)
        actual = helper_func(path)
        assert actual == expected, f"{helper_name}({path.name}) = {actual!r}, expected {expected!r}"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
