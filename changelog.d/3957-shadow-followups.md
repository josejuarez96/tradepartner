- #3957 shadow books: the desk's 'close below X, or at hold_days' sell now drives the stated-exit variant; nightly resumes from the last stored session; N straight failures alert once
### Changed
- discovery.records: the private _append is now the public append; shadow_cmd and picks.journal import it by name (#3957)
### Fixed
- shadow books: stated-exit passes the pick's own hold_days to the parser, so the desk's 'close below X, or at hold_days' condition exits the variant (#3957)
- discovery nightly: the shadow step resumes from the last stored session and appends only new sessions, and sends one run_failed alert after DISCOVERY_SHADOW_MAX_CONSECUTIVE_FAILURES (default 3) straight failures, reset by a success (#3957)
- shadow books: a resume recomputes when a held name's split or dividend was learned after the last stored row; an alert that could not be written is retried the next night (#3957)
