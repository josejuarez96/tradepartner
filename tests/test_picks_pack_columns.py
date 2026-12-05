"""The pack describes its own columns (#4136).

One registry (`pack.columns`) names every CSV column with its meaning, source, unit and window.
The CSV header is the registry; the pack writes `pack-<day>.columns.md` (every column with its
filled count this pack, and EMPTY / SOURCE OFF / STALE where so) and a short Columns section in
the `.md` that points to it. The desk prompts read that instead of naming columns themselves.
"""

from __future__ import annotations

import csv
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import pytest
from test_picks_pack_day import DAY, NOW, _build, _settings

from tradepartner.config import Settings
from tradepartner.picks import pack_cmd
from tradepartner.picks.pack import (
    FACT_BASES,
    FACT_SUFFIXES,
    FACTS,
    SOURCES,
    Column,
    PackConfig,
    columns,
    columns_files,
)
from tradepartner.picks.rules import Refused


def _pack(st: Settings, tmp_path: Path) -> tuple[list[dict[str, str]], list[str], str, str]:
    out = tmp_path / "pack.csv"
    pack_cmd.pack_picks(
        settings=lambda: st, clock=lambda: NOW, as_of=str(DAY), out=out, ticker=None,
        echo=lambda _: None, book="fast",
    )  # fmt: skip
    with out.open() as fh:
        reader = csv.DictReader(fh)
        rows, header = list(reader), list(reader.fieldnames or [])
    return (
        rows,
        header,
        out.with_suffix(".md").read_text(),
        out.with_suffix(".columns.md").read_text(),
    )


def test_every_registry_entry_is_complete_and_unique() -> None:
    cols = columns(PackConfig())
    names = [c.name for c in cols]
    assert len(names) == len(set(names))
    for c in cols:
        assert c.meaning and c.unit and c.rule, c.name
        assert c.source in SOURCES, c.name
    facts = {f"{n}_{b}{x}" for n in FACTS for b in FACT_BASES[n] for x in FACT_SUFFIXES}
    assert facts <= set(names)


def test_the_insider_flow_columns_follow_the_configured_windows() -> None:
    names = {c.name for c in columns(PackConfig(insider_short_days=3, insider_long_days=20))}
    assert {"insider_buy_usd_3d", "insider_sell_usd_20d"} <= names
    assert "insider_buy_usd_5d" not in names


def test_the_csv_header_is_the_registry(tmp_path: Path) -> None:
    st = _settings(tmp_path)
    _build(st)
    _, header, _, _ = _pack(st, tmp_path)
    assert header == [c.name for c in columns(PackConfig())]


def test_a_row_column_outside_the_registry_refuses_the_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    st = _settings(tmp_path)
    _build(st)
    real = pack_cmd._other_sources

    def extra(*a: object, **k: object) -> dict[str, dict[str, object]]:
        got = real(*a, **k)  # type: ignore[arg-type]
        for v in got.values():
            v["unregistered_col"] = 1
        return got

    monkeypatch.setattr(pack_cmd, "_other_sources", extra)
    with pytest.raises(Refused, match="unregistered_col"):
        _pack(st, tmp_path)


def test_the_columns_file_counts_each_column_and_flags_empty_ones(tmp_path: Path) -> None:
    st = _settings(tmp_path)
    _build(st)
    rows, _, md, full = _pack(st, tmp_path)
    assert len(rows) == 1
    ret_1d = next(ln for ln in full.splitlines() if ln.startswith("- ret_1d "))
    assert "1 of 1 filled" in ret_1d and "EMPTY" not in ret_1d
    delisting = next(ln for ln in full.splitlines() if ln.startswith("- delisting "))
    assert "0 of 1 filled" in delisting and "EMPTY" in delisting
    # a blank flag means "not flagged", never EMPTY; a source with no row at all is stale
    stale_flag = next(ln for ln in full.splitlines() if ln.startswith("- form4_stale "))
    assert "EMPTY" not in stale_flag and "STALE: no row stored" in stale_flag
    # every non-statement column has its own line; each statement group has one line
    for c in columns(PackConfig()):
        if not c.name.startswith(tuple(f"{n}_" for n in FACTS)):
            assert f"- {c.name} " in full, c.name
    for n in FACTS:
        for b in FACT_BASES[n]:
            assert f"- {n}_{b} " in full
    # each statement suffix is explained once in the file's header
    assert "about 90 a quarter, 364 a year, 0 an instant" in full
    assert "`<fact>_<basis>_known_at`" in full
    # the .md's section points to the file and names the empty columns, never a meaning list
    assert "## Columns" in md and "pack.columns.md" in md
    assert "delisting" in md.split("## Columns", 1)[1]


def test_a_gated_source_says_off_on_its_columns(tmp_path: Path) -> None:
    st = _settings(tmp_path, forms=False)
    _build(st)
    _, _, md, full = _pack(st, tmp_path)
    for name in ("n_13d_90d", "insider_buy_usd_5d", "form4_stale"):
        line = next(ln for ln in full.splitlines() if ln.startswith(f"- {name} "))
        assert "SOURCE OFF" in line, line
    assert "SOURCE OFF" in md.split("## Columns", 1)[1]


def test_a_stale_source_says_stale_on_its_columns(tmp_path: Path) -> None:
    st = _settings(tmp_path)
    _build(st)
    old = datetime(2026, 10, 31, 15, tzinfo=UTC)
    with duckdb.connect(st.store.path) as conn:
        conn.execute(
            "INSERT INTO sec_form4_transactions VALUES ('f4', '0001', 'ins1', 0, TRUE, FALSE, "
            "FALSE, FALSE, '2026-10-30', NULL, 'P', 'A', 100, 10, NULL, 'D', 'Common', NULL, "
            "?, ?, ?, 'x', 'filing')",
            [old, old, old],
        )
    _, _, md, full = _pack(st, tmp_path)
    line = next(ln for ln in full.splitlines() if ln.startswith("- insider_net_shares_30d "))
    assert "STALE" in line and "2026-10-31" in line, line
    section = md.split("## Columns", 1)[1]
    assert "STALE" in section and "insider_net_shares_30d" in section


def test_columns_files_is_pure_and_counts_non_zero() -> None:
    cols = (
        Column("a", "an a", "pack", "count", "as of the day"),
        Column("b", "a b", "form4", "USD", "last 30 days"),
    )
    rows: list[dict[str, object]] = [{"a": 0, "b": None}, {"a": 3}, {"a": 2, "b": ""}]
    short, full = columns_files(
        cols,
        rows,
        {"form4": "STALE: newest known_at 2026-10-31"},
        "x.columns.md",
        date(2026, 12, 1),
    )
    assert "- a — an a [pack; count; as of the day] — 3 of 3 filled, 2 non-zero" in full
    assert "- b " in full and "0 of 3 filled" in full and "EMPTY" in full and "STALE" in full
    assert "x.columns.md" in short


def test_equal_insider_windows_are_refused() -> None:
    with pytest.raises(ValueError, match="must differ"):
        PackConfig(insider_short_days=30, insider_long_days=30)
