- DP5 (#4065): one EDGAR batch of coupling components prepared outside the write lock and written under one short transaction with its work_units ledger rows (PR #4066).
### Added
- Batched EDGAR units: `ingest_units.run_batch` prepares a batch of coupling components with read-only connections and writes it under one short lock, with ledger rows, retry markers and per-CIK underived checks (#4065).
