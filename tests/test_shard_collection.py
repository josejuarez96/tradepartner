"""Shard preselection must preserve the collection and avoid importing other files."""

import os
import shutil
import subprocess
import sys
from pathlib import Path


def _collect(root: Path, count: int | None, index: int = 0) -> set[str]:
    env = os.environ.copy()
    env.pop("PYTEST_SHARD_COUNT", None)
    env.pop("PYTEST_SHARD_INDEX", None)
    if count is not None:
        env.update(PYTEST_SHARD_COUNT=str(count), PYTEST_SHARD_INDEX=str(index))
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "tests/"],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    return {line for line in result.stdout.splitlines() if line.startswith("tests/")}


def test_shard_union_disjoint_and_other_files_never_imported(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    shutil.copy(Path(__file__).with_name("conftest.py"), tests / "conftest.py")
    (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    for name in ("test_alpha.py", "test_beta.py", "test_gamma.py"):
        (tests / name).write_text(
            "from pathlib import Path\n"
            f"Path({str(tmp_path / (name + '.imported'))!r}).write_text('yes')\n"
            "def test_one(): pass\n"
            "def test_two(): pass\n"
        )
    split = tests / "lookahead"
    split.mkdir()
    (split / "test_backtest_invariance.py").write_text(
        "def test_split_one(): pass\ndef test_split_two(): pass\n"
    )
    unsharded = _collect(tmp_path, None)
    assert len(unsharded) == 8
    for count in (1, 2, 3):
        shards: list[set[str]] = []
        for index in range(count):
            for marker in tmp_path.glob("*.imported"):
                marker.unlink()
            items = _collect(tmp_path, count, index)
            shards.append(items)
            for name in ("test_alpha.py", "test_beta.py", "test_gamma.py"):
                belongs = any(item.startswith(f"tests/{name}::") for item in items)
                assert (tmp_path / f"{name}.imported").exists() == belongs
        assert set.union(*shards) == unsharded
        assert sum(map(len, shards)) == len(unsharded)
