"""#3658: the tests' use of private names (monkeypatch patches and private
imports from `tradepartner.*`) is ratcheted per file. The counts below are the
baseline measured on main; they may only go down.

Regenerate `tests/fixtures/private_coupling_baseline.json` after lowering a
count:
`uv run python tests/test_private_coupling.py`."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_TESTS = _REPO / "tests"
_BASELINE = _TESTS / "fixtures" / "private_coupling_baseline.json"
_REGENERATE = "uv run python tests/test_private_coupling.py"
_ADVICE = (
    "test through the public function or an injected argument; raise the baseline "
    "only with a reason in the PR"
)


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def _is_private(name: str) -> bool:
    """A private name starts with `_` and is not a dunder (`__x__`)."""
    return name.startswith("_") and not _is_dunder(name)


def _constant_string(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def scan(source: str) -> tuple[int, int]:
    """`(private_patches, private_imports)` for `source`, pure `ast` only,
    in a single parse and walk."""
    tree = ast.parse(source)
    patches = 0
    imports = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "setattr":
                args = node.args
                if len(args) >= 2:
                    name = _constant_string(args[1])
                    if name is not None and _is_private(name):
                        patches += 1
                        continue
                if len(args) >= 1:
                    value = _constant_string(args[0])
                    if value is not None and _is_private(value.split(".")[-1]):
                        patches += 1
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                module = node.module or ""
                if module == "tradepartner" or module.startswith("tradepartner."):
                    for alias in node.names:
                        if alias.name is not None and _is_private(alias.name):
                            imports += 1
    return patches, imports


def _private_patches(source: str) -> int:
    return scan(source)[0]


def _private_imports(source: str) -> int:
    return scan(source)[1]


def _scan() -> dict[str, dict[str, int]]:
    """Per-file counts over every `tests/**/*.py` (conftest and helpers
    included), keyed by the posix path under `tests/`; zero-count files left
    out."""
    counts: dict[str, dict[str, int]] = {}
    for path in sorted(_TESTS.rglob("*.py")):
        relative = path.relative_to(_REPO).as_posix()
        patches, imports = scan(path.read_text(encoding="utf-8"))
        if patches or imports:
            counts[relative] = {"patches": patches, "imports": imports}
    return counts


def _render(counts: dict[str, dict[str, int]]) -> str:
    return json.dumps(counts, indent=2, sort_keys=True) + "\n"


def _baseline() -> dict[str, dict[str, int]]:
    return json.loads(_BASELINE.read_text(encoding="utf-8"))


def _baseline_entry(baseline: dict[str, dict[str, int]], path: str) -> dict[str, int]:
    return baseline.get(path, {"patches": 0, "imports": 0})


def _grown(scan: dict[str, dict[str, int]], baseline: dict[str, dict[str, int]]) -> list[str]:
    """One line per file whose count is above its baseline (zero when the file
    has no baseline line, so a new file must be `(0, 0)`)."""
    grown: list[str] = []
    for path in sorted(scan):
        entry = scan[path]
        base = _baseline_entry(baseline, path)
        if entry["patches"] > base["patches"]:
            grown.append(f"{path}: patches baseline {base['patches']}, found {entry['patches']}")
        if entry["imports"] > base["imports"]:
            grown.append(f"{path}: imports baseline {base['imports']}, found {entry['imports']}")
    return grown


def _stale(scan: dict[str, dict[str, int]], baseline: dict[str, dict[str, int]]) -> list[str]:
    """One line per baseline entry that names a missing file or differs from
    the scan."""
    stale: list[str] = []
    for path, base in sorted(baseline.items()):
        if path not in scan:
            stale.append(f"{path}: baseline {base}, file has no count")
        elif scan[path] != base:
            stale.append(f"{path}: baseline {base}, found {scan[path]}")
    return stale


@pytest.fixture(scope="module")
def baseline() -> dict[str, dict[str, int]]:
    return _baseline()


@pytest.fixture(scope="module")
def scan_counts() -> dict[str, dict[str, int]]:
    return _scan()


def test_no_file_grows_its_private_coupling(
    scan_counts: dict[str, dict[str, int]], baseline: dict[str, dict[str, int]]
) -> None:
    grown = _grown(scan_counts, baseline)
    assert not grown, "private coupling grew:\n  " + "\n  ".join(grown) + f"\n{_ADVICE}"


def test_the_baseline_is_not_stale(
    scan_counts: dict[str, dict[str, int]], baseline: dict[str, dict[str, int]]
) -> None:
    stale = _stale(scan_counts, baseline)
    assert not stale, (
        "the baseline no longer equals the scan:\n  "
        + "\n  ".join(stale)
        + f"\nif a count dropped, lower the baseline in the same PR with `{_REGENERATE}`; "
        f"if one rose, {_ADVICE}"
    )


def test_the_baseline_file_is_sorted_and_minimal() -> None:
    text = _BASELINE.read_text(encoding="utf-8")
    data = json.loads(text)
    paths = list(data)
    assert paths == sorted(paths), "baseline keys must be sorted"
    assert len(paths) == len(set(paths)), "baseline keys must be unique"
    assert not any(entry["patches"] == 0 and entry["imports"] == 0 for entry in data.values()), (
        "a file with no private coupling has no baseline line"
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            'monkeypatch.setattr(mod, "_x", 1)\n'
            'mp.setattr("tradepartner.a._y", 1)\n'
            'monkeypatch.setattr(mod, "public", 1)\n'
            'setattr(obj, "_z", 1)\n'
            "from tradepartner.a import _helper, public\n"
            "from other import _q\n",
            (2, 1),
        ),
        ('monkeypatch.setattr(mod, "__x__", 1)', (0, 0)),
        ("from tradepartner.a import __x__", (0, 0)),
        ('setattr(obj, "_z", 1)', (0, 0)),
        ("from tradepartner.a import _helper", (0, 1)),
        ("from .tradepartner.a import _helper", (0, 0)),
    ],
)
def test_scan_counts_a_planted_private_patch_and_import(
    source: str, expected: tuple[int, int]
) -> None:
    assert scan(source) == expected


def test_a_dunder_is_not_private() -> None:
    assert scan('monkeypatch.setattr(mod, "__x__", 1)') == (0, 0)
    assert scan("from tradepartner.a import __x__") == (0, 0)


def test_growth_is_reported() -> None:
    scan_counts = {"tests/evil.py": {"patches": 3, "imports": 0}}
    baseline = {"tests/evil.py": {"patches": 2, "imports": 0}}
    assert _grown(scan_counts, baseline) == ["tests/evil.py: patches baseline 2, found 3"]


if __name__ == "__main__":
    _BASELINE.write_text(_render(_scan()), encoding="utf-8")
