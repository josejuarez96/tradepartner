task: T430 (PR #3993)
- T430 (#3993): the backtest bounds its raw_prices and long_short decision-frame reads to the sessions needed; results byte-identical to main.
### Changed
- Bound backtest raw price and long-short decision reads to the sessions needed for marking, ADV, and valuation, preserving point-in-time cuts and result bytes (#3992).
