"""The desk pack's .md stays small enough to be read whole (#3984, part 1).

The desk's analyst reads `pack-<day>.md` whole and only greps `pack-<day>.csv` (it would be
about 250k tokens). So the .md must stay under a context budget and never inline the CSV: a new
column, list or section can't silently bloat what every desk agent loads.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_picks import _store_with_bars, listing

from tradepartner.config import Settings
from tradepartner.picks import pack_cmd, record
from tradepartner.picks.rules import parse_pick_file

CHARS_PER_TOKEN = 4  # the desk's rough estimate of English text and tables
# The desk's context budget for the pack .md, in tokens (4 chars/token estimate). Chosen
# from a measurement on 12-05: the slow book's .md for this fixture (a 300-name universe, a
# 30-name book) is 3,614 chars, about 904 tokens (the fast book's is 2,519 chars, 630 tokens).
# The budget is about 1.5x the larger, so it catches silent bloat (a new list, a per-security
# column echoed into the .md) without flapping on a longer name. A PR that adds a section
# (#3977's candidate screen, #3981's press text) bumps this number in review, with the new size.
# #3977 (screen, source staleness): slow 6,394 chars (~1,598 tokens), fast 5,299 (~1,325);
# the budget stays about 1.5x the larger.
# #4136 (Columns section; the per-column meanings moved to `pack-<day>.columns.md`): slow 6,617
# chars (~1,654 tokens), fast 5,522 (~1,380); the section itself is ~354 tokens here.
PACK_MD_TOKEN_BUDGET = 2_400
# The CSV has one row per universe name; the .md may show tables (the held book, movers) but
# never anything near the universe. Anything near the universe size means the CSV was inlined.
MAX_CSV_LIKE_ROWS_IN_MD = 60
UNIVERSE = 300
BOOK = 30


def _build(settings: Settings, book: str, tmp_path: Path) -> tuple[str, Path]:
    tickers = [f"T{i:03d}" for i in range(UNIVERSE)]
    _store_with_bars(settings, tickers, days=36)
    now = datetime(2026, 12, 4, 22, tzinfo=UTC)
    rows = [f"{t},{1 / BOOK:.4f},why {t}: a cited reason for holding it" for t in tickers[:BOOK]]
    record.store_list(tmp_path / "data" / "picks", parse_pick_file(listing(*rows)), now, 26)
    out = tmp_path / "pack.csv"
    pack_cmd.pack_picks(
        settings=lambda: settings,
        clock=lambda: datetime(2026, 12, 12, 12, tzinfo=UTC),
        as_of="2026-12-10",
        out=out,
        ticker=None,
        echo=lambda _: None,
        book=book,
    )
    return out.with_suffix(".md").read_text(encoding="utf-8"), out


def test_pack_md_stays_under_the_token_budget(settings: Settings, tmp_path: Path) -> None:
    md, _ = _build(settings, "slow", tmp_path)
    tokens = len(md) / CHARS_PER_TOKEN
    assert tokens <= PACK_MD_TOKEN_BUDGET, (
        f"the pack .md is ~{tokens:.0f} tokens, over the desk's {PACK_MD_TOKEN_BUDGET} budget; "
        "trim it, or raise the budget in review"
    )


def test_pack_md_never_inlines_the_csv(settings: Settings, tmp_path: Path) -> None:
    md, csv_path = _build(settings, "slow", tmp_path)
    csv_lines = csv_path.read_text(encoding="utf-8").splitlines()
    assert len(csv_lines) - 1 == UNIVERSE  # the fixture is full size: one CSV row per name
    md_rows = [ln for ln in md.splitlines() if ln.count(",") >= 5 or ln.count("|") >= 5]
    assert len(md_rows) <= MAX_CSV_LIKE_ROWS_IN_MD
    # no universe name beyond the held book appears as a row of its own
    assert csv_lines[0] not in md
    assert sum(f"T{i:03d}" in md for i in range(BOOK, UNIVERSE)) < UNIVERSE // 10


@pytest.mark.parametrize("book", ["fast"])
def test_the_fast_pack_md_also_stays_under_the_budget(
    settings: Settings, tmp_path: Path, book: str
) -> None:
    md, _ = _build(settings, book, tmp_path)
    assert len(md) / CHARS_PER_TOKEN <= PACK_MD_TOKEN_BUDGET
