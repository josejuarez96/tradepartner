- trade_cost refuses a finite input whose cost overflows instead of returning inf
### Fixed
- trade_cost raises ValueError when a finite notional overflows the cost instead of returning inf (#3694)
