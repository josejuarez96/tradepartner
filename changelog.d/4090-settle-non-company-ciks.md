- maintain settles the ~283k queued CIKs that file no form a per-CIK builder reads in one bulk write, no batch build (#4090)
### Fixed
- `maintain` no longer batch-builds CIKs that file no form any per-CIK stage reads (funds, individuals, Form 4/13D-only filers): their units are settled `done` in one short write; a later relevant filing makes them stale again (#4090).
