- A held store's raw "Database file is locked" error now maps to `locked` on the ingest read path, so a chunk is never `failed` and FRED no longer waits out the same lock (#4063).
### Fixed
- Ingest read path: a DuckDB raw "Database file is locked" IOException is treated as `locked`, never `failed`, so FRED does not wait out a held store's lock (#4063).
