- CLI start no longer imports empyrical (about 1.0 s vs 2.1 s cold import of tradepartner.cli on a busy machine); metrics import it where used (#3593, PR #4189).
### Changed
- Backtest metrics import empyrical lazily, so CLI start skips empyrical and scipy.stats (#3593).
