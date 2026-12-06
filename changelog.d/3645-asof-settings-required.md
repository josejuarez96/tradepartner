- refactor(store): require settings in four asof readers; add boundary test
### Added
- tests/store/test_asof_settings_required.py pins the new signatures
- tests/test_settings_boundary.py + baseline guards get_settings() below CLI
### Changed
- Four asof readers now require explicit settings: price_jumps_as_of, sec_filing_events_as_of, sec_form4_transactions_as_of, unvalued_spin_offs_as_of
