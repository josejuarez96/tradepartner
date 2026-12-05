"""No backtest, universe or signal module imports `store.work_units` (spec #4035 req 13,
Point in time test (c); DP4b #4056).

The ledger is current state with no `known_at`: which units are current now says
nothing about what was known at a past t, so a point-in-time reader must never branch
on it. A text scan, not only an import walk, so a dynamic import or a string module
path is caught too. `registry.data_vintage` (DP8) may read the census; it is not a
backtest, universe or signal module, and this guard does not follow imports.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "src" / "tradepartner"

#: The point-in-time readers the spec names: every backtest module (the signals live
#: there: `backtest/signals.py`, `backtest/signals_combined.py`) and `universe.py`.
_GUARDED = sorted([*(_SRC / "backtest").rglob("*.py"), _SRC / "universe.py"])

_NAMES = re.compile(r"work_units")


def test_the_guarded_set_holds_the_backtest_package_universe_and_signals() -> None:
    names = {path.relative_to(_SRC).as_posix() for path in _GUARDED}
    assert {"universe.py", "backtest/signals.py", "backtest/run.py"} <= names
    assert (_SRC / "store" / "work_units.py").is_file()


@pytest.mark.parametrize("path", _GUARDED, ids=lambda p: p.relative_to(_SRC).as_posix())
def test_a_point_in_time_module_never_names_the_ledger(path: Path) -> None:
    assert not _NAMES.search(path.read_text()), path


def test_the_scan_catches_every_spelling() -> None:
    for text in (
        "from tradepartner.store import work_units",
        "from tradepartner.store.work_units import census",
        "importlib.import_module('tradepartner.store.work_units')",
        "conn.execute('SELECT * FROM work_units')",
    ):
        assert _NAMES.search(text), text
