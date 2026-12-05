- as-of chained reads pre-filter the scan (3-4x faster on fixture scale); fork warning logs once per (t, fork set) (#3343, #4026, PR #4043)
### Changed
- Chain-aware as-of reads pre-filter the stored security id so scoped reads no longer scan the whole table; the forked-predecessor warning logs once per (t, fork set) per process (#3343, #4026).
