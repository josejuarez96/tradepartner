- #3912 item 1: an external-selections backtest family runs a frozen, timestamped list file (snapshot per known_at, tickers resolved as of known_at, weights pass through) (#3948)
### Added
- Backtest `external` family: runs a frozen CSV/parquet selections file through the engine's universe, costs and delisting exits, with as-of ticker resolution (#3948).
