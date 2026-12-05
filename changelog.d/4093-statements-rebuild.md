- maintain --stage statements rebuilds a CIK's statement facts from cache when its unit is stale by rules digest or has no ledger row; STATEMENTS_RULES_VERSION 14 re-queues units done without it (#4093)
### Fixed
- `maintain` batches rewrite a CIK's statement facts (delete-then-insert, as `--rebuild-statement-facts`) when its statements unit is stale by rules digest, so a new tag reaches old filings; units marked done before the fix go stale (#4093).
