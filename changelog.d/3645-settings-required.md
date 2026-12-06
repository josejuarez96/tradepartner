refactor(store): require settings in four store/asof.py readers

- `price_jumps_as_of`, `sec_filing_events_as_of`, `sec_form4_transactions_as_of`,
  `unvalued_spin_offs_as_of` now take a required `settings: Settings` keyword-only
  parameter (no default). The internal `get_settings()` fallbacks are removed.
- `_require_sec_forms_read` also takes a required `Settings` argument.
- `tests/lookahead/test_successor_chains.py` updated to pass `settings=` to
  `price_jumps_as_of`.
- New test `tests/store/test_asof_settings_required.py` asserts the four readers
  reject a call without `settings`.
- New test `tests/test_settings_boundary.py` with baseline
  `tests/fixtures/get_settings_baseline.txt` enforces that no new
  `get_settings()` calls appear below the CLI layer.

Closes #3645.
