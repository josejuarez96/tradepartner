- repair-dividends retracts a stored dividend equal to the sum of its key's other dividends and keeps the legs; clone: 13 combined rows, 0 after (#4099)
### Fixed
- repair-dividends also retracts a combined dividend row stored beside its legs (within alpaca.combined_dividend_tolerance), so the payment counts once (#4099)
