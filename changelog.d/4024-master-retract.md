task: T425 (PR #4025)
- master-retract --apply voids a false master row for every T via retracted_rows (schema v50); repair restore puts it back
### Added
- master-retract --apply moves every revision of an underived securities, listings or chain key into retracted_rows (schema version 50) instead of a forward-only revision, so no read at any T returns it; repair restore returns it with its original known_at
