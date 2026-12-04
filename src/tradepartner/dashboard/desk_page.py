"""Desk page: the paper pick books against SPY and QQQ, one block per book.

Read-only. Numbers come from `desk_data` (which computes through `picks.score`). All
stored text (tickers, reasons) is drawn with `st.text` and `st.dataframe`, never as
markdown or HTML, since the reasons are LLM-written. The computation is cached per
session, keyed on the store and the records files, so a rerun does not redo it.
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path

import altair as alt
import duckdb
import polars as pl
import streamlit as st

from tradepartner.config import Settings, get_settings
from tradepartner.dashboard import desk_data, header, theme
from tradepartner.picks.commands import picks_dir
from tradepartner.picks.rules import PicksConfig

_CHART_SCHEMA: dict[str, pl.DataType] = {
    "session": pl.Date(),
    "series": pl.Utf8(),
    "index": pl.Float64(),
}


def _stamp(path: Path) -> tuple[int, int]:
    try:
        st_ = os.stat(path)
    except OSError:
        return (0, 0)
    return (st_.st_mtime_ns, st_.st_size)


def _fingerprint(settings: Settings) -> tuple[object, ...]:
    """What a cached result depends on: the store file and every records file."""
    root = picks_dir(settings, PicksConfig())
    files = sorted(root.rglob("*.jsonl")) if root.is_dir() else []
    return (
        settings.store.path,
        _stamp(Path(settings.store.path)),
        tuple((str(f), _stamp(f)) for f in files),
    )


@st.cache_data(ttl=300, show_spinner="Scoring the books")
def _cached(
    _conn: duckdb.DuckDBPyConnection,
    _settings: Settings,
    fingerprint: tuple[object, ...],
    hour: str,
    _now: datetime,
) -> list[desk_data.BookView]:
    """`hour` and `fingerprint` key the cache; the read time itself (`_now`, unhashed) is the
    cutoff for stored facts, so a bar stored mid-hour shows once the store file changes."""
    return desk_data.build_desk(_conn, _settings, _now)


def _chart(view: desk_data.BookView, palette: theme.Palette) -> None:
    rows = [
        {"session": d, "series": name, "index": v}
        for name, points in view.chart.items()
        for d, v in points
    ]
    names = list(view.chart)
    colors = [palette.accent, palette.text_secondary, palette.series[1]]
    chart = (
        alt.Chart(pl.DataFrame(rows, schema=_CHART_SCHEMA).to_pandas())
        .mark_line(strokeWidth=2)
        .encode(
            x=alt.X("session:T", title=None),
            y=alt.Y("index:Q", title="rebased to 100", scale=alt.Scale(zero=False)),
            color=alt.Color(
                "series:N",
                scale=alt.Scale(domain=names, range=colors[: len(names)]),
                legend=alt.Legend(title=None, orient="top"),
            ),
            tooltip=[alt.Tooltip("session:T"), "series:N", alt.Tooltip("index:Q", format=".2f")],
        )
    )
    st.altair_chart(theme.style(chart, palette), theme=None, width="stretch")


def _book(view: desk_data.BookView, palette: theme.Palette) -> None:
    with st.container(border=True):
        st.subheader(re.sub(r"([\\`*_{}\[\]()#+.!|<>~$-])", r"\\\1", view.book_id))
        pairs = desk_data.headline(view)
        cols = st.columns(min(len(pairs), 6))
        for i, (label, text) in enumerate(pairs):
            cols[i % len(cols)].metric(label, text)
        _chart(view, palette)
        st.markdown("**Holdings**")
        st.dataframe(
            pl.DataFrame(
                {
                    "ticker": [h.ticker for h in view.holdings],
                    "weight": [h.weight for h in view.holdings],
                    "entered": [h.entry for h in view.holdings],
                    "return": [h.ret for h in view.holdings],
                    "reason": [h.reason for h in view.holdings],
                }
            ),
            hide_index=True,
            column_config={
                "weight": st.column_config.NumberColumn(format="percent"),
                "return": st.column_config.NumberColumn(format="percent"),
            },
        )
        st.markdown(f"**Latest list ({view.latest_list})**")
        st.text("Buys: " + (", ".join(view.buys) or "none"))
        st.text("Sells: " + (", ".join(view.sells) or "none"))
        st.markdown("**Data age**")
        st.text("\n".join(desk_data.age_text(s) for s in view.sources))


def render(conn: duckdb.DuckDBPyConnection, settings: Settings | None = None) -> None:
    """Draw the Desk page (scored on the shell's read-only connection)."""
    if settings is None:
        settings = get_settings()
    st.header("Desk")
    now = header.now()
    views = _cached(
        conn,
        settings,
        _fingerprint(settings),
        now.replace(minute=0, second=0, microsecond=0).isoformat(),
        now,
    )
    if not views:
        base = PicksConfig()
        pending, without = desk_data.pending_books(
            conn, picks_dir(settings, base), base.book_id, [], now
        )
        states = desk_data.states(without, pending)
        st.text(
            "\n".join(states)
            or "No pick lists yet. Nothing to score until the first list is stored."
        )
        return
    st.text("\n".join(desk_data.sentence(v) for v in views))
    palette = theme.palette()
    for v in views:
        _book(v, palette)
