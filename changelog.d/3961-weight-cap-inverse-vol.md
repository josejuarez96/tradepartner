- Opt-in per-name weight cap and inverse-volatility sizing in the backtest engine (portfolio.max_weight, sizing, vol_lookback_sessions); defaults off, results unchanged (PR #3963).
### Added
- Backtest portfolio construction: optional per-name weight cap (excess redistributed pro rata, refused when unmeetable) and inverse-volatility weights from trailing daily-return sigma, with counted exclusions (#3961).
