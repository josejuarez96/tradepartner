- Desk pack describes its own columns: one registry, a generated columns file with filled counts and EMPTY/OFF/STALE flags, a short Columns section in the .md (#4136)
### Added
- `picks pack` writes `pack-<day>.columns.md` (every CSV column's meaning, source, unit, window and filled count, with EMPTY, SOURCE OFF and STALE flags) from one column registry, and a short Columns section in the .md; the CSV header is the registry and an unregistered column refuses the pack (#4136).
