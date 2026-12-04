- Only the dead ALPACA_PAPER env name and names with an unknown section now warn; every other misspelt setting is still refused (#3790).
### Fixed
- An unknown or misspelt env name warns on stderr instead of refusing to load settings; only the dead ALPACA_PAPER name and names with an unknown section warn, every other misspelt setting (STORE_PATH, RISK_*, COSTS_*) is still refused (#3790).
