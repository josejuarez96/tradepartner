- Seed final pass: statement-facts and filing-events loops have their own phases and ticks; phase changes always write the heartbeat (#4016, PR #4023)
### Fixed
- The seed's final pass no longer shows a stale 'fetch companies' heartbeat: each per-CIK loop reports its own phase and ticks, and a phase change is never throttled away (#4016)
