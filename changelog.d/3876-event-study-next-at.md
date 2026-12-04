- Skipped and counted an event-study event known after its own entry open instead of raising StopIteration
### Fixed
- The causal matching pool no longer raises StopIteration for an event whose known_at is after its own entry open; it is skipped and counted as n_dropped_entry_after_open_<group>. The known_at <= entry-open filter is unchanged.
