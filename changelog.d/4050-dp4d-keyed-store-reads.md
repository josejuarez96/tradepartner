- DP4d (#4050): keyed master reads (snapshot history, underived, chain candidates) and per-CIK underived checks (schema v51 underived_checks), so a batch reads only its own CIKs
### Added
- Schema v51 `underived_checks`; keyed `stored_snapshot_history`, `stored_underived`, `underived_as_of` and `stored_chain_candidates` (DP4d, #4035)
