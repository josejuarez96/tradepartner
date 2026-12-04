### Fixed
- Nightly failure alerts use the store-busy delivery fallback and retry after no channel delivers; shadow streaks honor the passed discovery config, use a structured outcome, and avoid duplicate alerts after a streak-file write failure. Hand-edited negative streak counts start at one. (#3983)

### Changed
- Documented and pinned the frozen-history behavior when a late corporate action forces shadow recomputation. (#3983)
