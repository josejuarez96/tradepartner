- #4083 (PR #4084): maintain's batch skip check and prepare read a batch's own CIKs by list, not a CIK range, so the first batch no longer runs out of DuckDB memory on the full store.
### Fixed
- maintain: a batch's index scan reads only its own CIKs (a semi-join on the list), so a priority-ordered batch spanning the CIK space no longer overruns the 2 GB DuckDB cap (#4083).
