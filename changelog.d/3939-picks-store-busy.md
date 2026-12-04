- #3939: pick-book exits and reconcile wait for a held store; a hard loss liquidates through a store lock; a lock timeout is a clear refusal that leaves the kill switch open
### Fixed
- Pick book: store reads wait `store.lock_retry_seconds` for another process's write lock; a hard-loss liquidation goes ahead when the store stays locked (window and splits journaled as unverified); a lock timeout is a distinct refusal (`refused_store_busy`) that does not engage run_failed (#3939).
