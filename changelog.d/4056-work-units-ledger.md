- DP4b (#4056, PR #4057): schema 51 work_units ledger and the staleness scan (CIK-sliced GROUP BY, stat-only caches); stale set covers the touched set on the 100-night fixture.
### Added
- `work_units` ledger (schema 51) and `store/work_units.py`: the per-stage staleness scan and ledger readers for data processing v2 (#4056).
