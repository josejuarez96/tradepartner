- #3645 (PR #4208): four store/asof.py readers take a required settings; a ratchet test stops new get_settings() calls below the CLI.
### Changed
- `price_jumps_as_of`, `sec_filing_events_as_of`, `sec_form4_transactions_as_of` and `unvalued_spin_offs_as_of` require `settings` (no default, no `get_settings()` fallback); a baseline test caps `get_settings()` calls below the CLI (#3645).
