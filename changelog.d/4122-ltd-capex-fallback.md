- long_term_debt and capex read their parent totals (LongTermDebtAndCapitalLeaseObligations, PaymentsToAcquireProductiveAssets) as fallbacks; roll out with maintain --stage statements (#4122, #4123)
### Fixed
- `long_term_debt` falls back to `LongTermDebtAndCapitalLeaseObligations` and `capex` to `PaymentsToAcquireProductiveAssets` when a filing lacks the first tag, per filing and period; the mixed `LongTermDebt`, components and lease lines stay excluded (#4122, #4123).
