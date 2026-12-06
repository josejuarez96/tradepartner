- refactor(adapters): extract the failed-filings store from EdgarFilingSource (first split slice)
### Added
- New FailedFilingsStore class in adapters/edgar_failure_store.py owns failed_filings.json persistence (load, save, lock) and the pure accepted()/quarantined() predicates. EdgarFilingSource keeps the run tallies and merge logic; its private facade delegates to the store so all existing tests pass unchanged.
