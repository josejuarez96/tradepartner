- Research jump guard: explore and backtest signal reads drop name-months with a fake price jump (missing or wrong split); config jump_guard, count logged per run ([#4173](https://github.com/josejuarez96/tradepartner/pull/4173)).
### Added
- Research jump guard (#4169): name-months with a day at or beyond +100%/-60% near an integer ratio and no stored split, or a split off by 2x, are dropped from explore reads and momentum/combined signal reads; counted per run; `jump_guard` config section.
