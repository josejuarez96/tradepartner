- Reuse one lazily built fixture store template per pytest worker, copying it privately for each test; CI shards skip test files assigned to other shards before import (#3347).
### Changed
- perf(tests): fixture stores use per-worker templates and shards collect their assigned files before test import.
