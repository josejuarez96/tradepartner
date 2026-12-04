"""The `slow` speed tier (#3647): registered, strict, and marked from the shard weights.

`tests/conftest.py` already holds an estimated CPU-seconds weight per heavy shard unit
for CI sharding. The same table marks the slow tier, so `uv run pytest -m "not slow"`
is the quick part of the suite without a second list of slow files.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import conftest
import pytest

_ROOT_DIR = Path(__file__).parent.parent


class _FakeItem:
    """The attributes `pytest_itemcollected` reads, with a recording `add_marker`."""

    def __init__(self, relpath: str, nodeid: str) -> None:
        self.path = _ROOT_DIR / relpath
        self.nodeid = nodeid
        self.config = SimpleNamespace(rootpath=_ROOT_DIR)
        self.marks: list[str] = []

    def add_marker(self, marker: pytest.MarkDecorator) -> None:
        self.marks.append(marker.name)


def test_slow_is_registered_and_markers_are_strict() -> None:
    options = tomllib.loads((_ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8"))["tool"][
        "pytest"
    ]["ini_options"]
    assert [m for m in options["markers"] if m.startswith("slow:")], options["markers"]
    assert "--strict-markers" in options["addopts"].split()


def test_a_listed_unit_is_slow_and_an_unlisted_one_is_not() -> None:
    assert conftest.is_slow_unit("tests/test_health.py") is True
    assert conftest.is_slow_unit("tests/unlisted.py") is False
    split_file = next(iter(conftest._SPLIT_BY_TEST))
    node_keys = [k for k in conftest._HEAVY_TEST_FILE_WEIGHTS if k.startswith(f"{split_file}::")]
    assert node_keys
    assert conftest.is_slow_unit(node_keys[0]) is True
    # The split file as a whole is not a unit: an unlisted node id of it is fast.
    assert conftest.is_slow_unit(f"{split_file}::test_not_in_the_table") is False


def test_collection_marks_an_item_of_a_heavy_file() -> None:
    heavy = _FakeItem("tests/test_health.py", "tests/test_health.py::test_one")
    light = _FakeItem("tests/test_calendar.py", "tests/test_calendar.py::test_one")
    conftest.pytest_itemcollected(heavy)  # type: ignore[arg-type]
    conftest.pytest_itemcollected(light)  # type: ignore[arg-type]
    assert heavy.marks == ["slow"]
    assert light.marks == []


def _inner_pytest(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run pytest in a child against this repo's `[tool.pytest.ini_options]`."""
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(_ROOT_DIR / "pyproject.toml"), *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_a_mistyped_marker_fails_collection(tmp_path: Path) -> None:
    test_file = tmp_path / "test_typo.py"
    test_file.write_text("import pytest\n\n@pytest.mark.slwo\ndef test_x():\n    pass\n")
    done = _inner_pytest(
        tmp_path, "--rootdir", str(tmp_path), "-p", "no:cacheprovider", str(test_file)
    )
    assert done.returncode != 0, done.stdout
    assert "'slwo' not found in `markers`" in done.stdout + done.stderr


def test_not_slow_deselects_a_heavy_file_at_real_collection(tmp_path: Path) -> None:
    done = _inner_pytest(
        tmp_path,
        "--rootdir",
        str(_ROOT_DIR),
        "-p",
        "no:cacheprovider",
        "--collect-only",
        "-q",
        "-m",
        "not slow",
        str(_ROOT_DIR / "tests" / "test_health.py"),
    )
    assert done.returncode == 5, done.stdout + done.stderr  # every item deselected
    assert "deselected" in done.stdout
