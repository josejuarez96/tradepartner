- A registered `slow` marker (heavy shard units marked at collection) and strict markers: `uv run pytest -m "not slow"` is the fast local tier ([#3734](https://github.com/josejuarez96/tradepartner/pull/3734)).
### Added
- tests: a `slow` marker set at collection from the shard weight table (`_SLOW_UNIT_WEIGHT_S`), so `uv run pytest -m "not slow"` runs the fast tier; `--strict-markers` makes a mistyped marker fail collection (#3647).
