- health --coverage counts the ingest's own staleness population (one shared function); OTC, NONE and off-list names print as separate lines (#4106, PR #4130)
### Fixed
- `health --coverage` no longer counts OTC, NONE and off-list listings as missing; it reads the daily ingest's staleness population and prints the excluded buckets, no-symbol and stale names apart (#4106).
