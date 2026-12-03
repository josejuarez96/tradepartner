"""Exploratory event questions over the point-in-time store (spike, #3768).

`tradepartner explore run <file>` answers "what happens after event X" from a small
TOML question file, in seconds, over the existing as-of readers. It is **not** a
backtest: it registers no trial, writes nothing to the store, and never reads at or
beyond the earliest registered holdout start. Every run is appended to an exploration
log so the breadth of looking stays on record.
"""
