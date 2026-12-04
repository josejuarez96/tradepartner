- #3941: picks run sells a held name past its stated hold_days or at its checkable sell condition (no top-up); new exits-only picks manage --book; ledger horizon is the pick's stated hold
### Added
- `picks manage --book <b>`: an exits-only run with no list. It closes only the held names past the profile's hold limit, past the pick's stated hold_days, or at their checkable sell condition. Dry run by default (#3941).
### Fixed
- `picks run` no longer tops up a pick past its stated hold_days or at its checkable sell condition on a close known by the run. It sells it, journaled `stated_hold` / `sell_condition`. The ledger horizon is the pick's stated hold (#3941).
