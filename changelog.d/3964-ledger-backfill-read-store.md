- The ledger backfill (picks predict --backfill) reads the store through read_store, so another process's write lock is a busy refusal, not an IO error (#3964 item 2).
### Fixed
- picks predict --backfill waits for a store write lock and refuses as busy instead of failing with an IO error (#3964).
