- Spec drafted: data processing v2 (#4035): EDGAR work as (stage, CIK) units with a work_units ledger, per-stage digests, coupled batches outside the lock, yielding maintenance and per-unit completeness; 10 S/M tasks.
### Added
- `docs/specs/data-processing-v2.md`: the five owner principles as acceptance numbers (≤ 1 batch / 120 s lost on a kill, ≤ 4 GB maintenance RSS, ≤ 2 GB transient disk, prices by 19:15 ET while maintenance runs), the ledger, migration without a reseed and the phased build tasks (#4035).
