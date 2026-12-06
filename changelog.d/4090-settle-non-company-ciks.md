- maintain settles the ~281k queued CIKs that file no form a per-CIK builder reads in one bulk write, no batch build (#4090)
### Fixed
- `maintain` no longer batch-builds CIKs that file no form any per-CIK stage reads (individuals and Form 3/4/13D/D-only filers, about 281k of 340k on the full store): their units are settled `done` in one short write; a later relevant filing makes them stale again (#4090).
