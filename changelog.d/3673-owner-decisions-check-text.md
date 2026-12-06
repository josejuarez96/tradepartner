- Fresh-store `owner_decisions.kind` CHECK now matches a migrated store's text; schema-equivalence baseline empty (PR #4178).
### Fixed
- A fresh store (lab schema applied) and a migrated store printed `owner_decisions.kind`'s CHECK with the same values in a different order. `apply_lab_schema` now leaves `trial_results.status` and `owner_decisions.kind` as the migration path leaves them (`lab_schema.MIGRATED_STATUSES`, `MIGRATED_DECISION_KINDS`), so both paths emit identical CHECK text and `KNOWN_DIFFERENCES_WITH_LAB` is empty. (#3673)
