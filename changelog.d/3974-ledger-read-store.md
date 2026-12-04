- Every picks ledger store read (predict, predict --backfill, resolve, correct) goes through read_store, so another process's write lock is a busy refusal, not an IO error (#3974, from #3964).
### Fixed
- picks predict, resolve and correct wait for a store write lock and refuse as busy instead of failing with an IO error (#3974).
