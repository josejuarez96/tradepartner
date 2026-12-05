- #4079: maintain's FSN refresh runs on the real EDGAR adapter: the bound, seeded stored index stands in for the full filing_index() walk; renewed adapters refresh too (PR #4081)
### Fixed
- `maintain` (not dry-run) no longer dies in its FSN refresh on the real EDGAR adapter; renewed adapters refresh too (#4079)
