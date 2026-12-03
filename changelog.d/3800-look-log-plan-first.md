- explore looks are pre-registered: plan row before the read, config fence 2024-01-01, code-computed pass, duplicate and budget refusal (#3800)
### Added
- `explore run` writes a plan row (spec text, hashes, expected sign, pass rule, proposer) before any store read and a result row with a code-computed `passed` (same-date |t| >= 3, same sign in all eras, >= 100 independent events); `explore.fence_date` (2024-01-01) is taken with the earlier registered holdout and a read with neither is refused; duplicate specs are refused; 12 looks and 5 follow-ups per question.
