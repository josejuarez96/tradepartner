- DP6: `tradepartner maintain`, `data units` and `maintain --adopt` (data processing v2): resumable, yielding, disk-bounded batches; adoption per Migration 1-3; legacy ok row (req 15) (#4069)
### Added
- `tradepartner maintain [--stage S] [--max-minutes N] [--adopt] [--dry-run]`: works through stale and pending EDGAR units in coupled batches, yields to waiting jobs and quiet intervals (including a batch's horizon), stops `paused_disk` at the floor; `--adopt` writes ledger rows for what the store proves (#4069)
- `tradepartner data units [--stage S]`: the unit ledger's census (#4069)
- `edgar.units_enabled` (default off): with it on, `ingest --rebuild-index` and `--statement-backfill` route to `maintain` (#4069)
