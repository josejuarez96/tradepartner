- duplicate_dividends and the reviewed-list gate now catch a combined dividend row beside its legs (11 keys on the store; legs apply, combined unapplied until reviewed) ([#4126](https://github.com/josejuarez96/tradepartner/pull/4126))
### Fixed
- A combined dividend row stored beside its legs (RLI 2026-11-30: 3.00 + 0.18 + 3.18) is now flagged by `duplicate_dividends` and left unapplied by the reviewed-list gate of the total-return reads, which apply the legs once (#4098).
