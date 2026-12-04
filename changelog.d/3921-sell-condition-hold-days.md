- The journal now checks the desk's 'close below X, or at hold_days' sell condition, recording hold_days as a stated plan only (#3921).
### Fixed
- The journal checks 'close below X, or at hold_days' (hold_days read as the pick's own N sessions after entry, recorded as stated_time_exit_met: the desk's plan, never enforced) instead of leaving it unchecked (#3921).
