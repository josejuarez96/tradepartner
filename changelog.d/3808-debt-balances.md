- Debt balances: long_term_debt (LongTermDebtNoncurrent) and long_term_debt_current stored; total debt computed at read time, never from the mixed tag (PR #3812, class B, with #3797)
### Added
- Statement facts: long_term_debt and long_term_debt_current are extracted; store.total_debt sums them per filing at read time, never from LongTermDebt (#3808).
