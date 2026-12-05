- ingest.fetch_exchanges (off by default) can fetch CBOE_BZX/NYSE_ARCA listings without widening the universe; turning it on is the owner's call (#4105)
### Added
- `ingest.fetch_exchanges`: fetch bars for listings on the named off-list venues (e.g. CBOE_BZX, NYSE_ARCA) without adding them to the universe or the staleness denominator; default none (#4105).
