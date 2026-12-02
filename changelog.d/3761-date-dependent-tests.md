- Fixed two wall-clock-dependent tests (shakedown span, record_trial_state repair runs) that broke main on 2026-12-02 (#3761).
### Fixed
- Two tests no longer depend on today's date: they freeze the registry clock instead of assuming it is before 2026-12-01 (#3761).
