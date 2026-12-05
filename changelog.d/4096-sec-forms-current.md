- #4096 (PR #4112): the nightly writes current Form 4 and 13D for a 7-day window, apart from the history; `ingest --source edgar --sec-forms-since` catches up one day at a time; SIGUSR1 never kills ingest (#4074).
### Fixed
- The nightly SEC-forms step now writes the current Form 4 and 13D filings (last `events.sec_forms_current_days` days, own lock), not a 13D scan from 2016 that never finished; `ingest --source edgar --sec-forms-since DATE` is a bounded, yielding catch-up; ingest dumps its stack on SIGUSR1 instead of dying (#4096, #4074).
