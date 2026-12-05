- Long EDGAR seed and statement backfill jobs write throttled progress heartbeats; `tradepartner jobs` reads them and can request an on-demand SIGUSR1 stack dump (#4005)
### Added
- `data/progress/<job>.json` and `data/logs/stack-<pid>.txt` for store-free operator look-in during long jobs (#4005)
