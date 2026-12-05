- Fingerprint hashes a hand-bumped EDGAR_SCHEMA_VERSION (49), not the store schema version, so non-EDGAR migrations no longer force a reseed (#4029, PR #4030)
### Fixed
- A store migration to a non-EDGAR table no longer changes the EDGAR build fingerprint (#4029); a guard test pins the EDGAR-derived table shape to EDGAR_SCHEMA_VERSION.
