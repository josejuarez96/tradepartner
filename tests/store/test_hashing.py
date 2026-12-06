"""Pin every file-SHA-256 call path to `hashlib.sha256` (issue #3596).

The shared helper streams 1 MiB chunks; the digests stored by the archive,
restamp precheck and research code must stay equal to a whole-file hash.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tradepartner.store.hashing import file_sha256
from tradepartner.store.restamp_precheck import file_sha256 as restamp_file_sha256

_SIZES = {"empty": 0, "three": 3, "past_chunk": (1 << 20) + 1}


@pytest.fixture(params=sorted(_SIZES))
def sample(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    path = tmp_path / f"{request.param}.bin"
    path.write_bytes(b"abc" if request.param == "three" else b"x" * _SIZES[request.param])
    return path


def test_every_copy_matches_hashlib(sample: Path) -> None:
    expected = hashlib.sha256(sample.read_bytes()).hexdigest()
    assert file_sha256(sample) == expected
    assert restamp_file_sha256(sample) == expected
    assert len(expected) == 64
