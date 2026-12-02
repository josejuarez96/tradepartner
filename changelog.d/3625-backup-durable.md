- Store backup is fsynced, SHA-256 hashed, test-opened read-only; crashed pre-migration copies swept after 24h (#3625)
### Changed
- `store backup` and the pre-migration backup now fsync the copy, WAL, manifest and directory, record `store_sha256` / `wal_sha256`, and open the copy read-only once; a crashed pre-migration copy is swept after `store.orphan_backup_min_age_hours` (default 24) (#3625).
