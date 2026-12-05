- #4153: the 18:30 ingest runs prices only (~1-2 min, was median ~36); EDGAR runs as its own 19:00 job with statements via a 30-min maintain step
### Changed
- The scheduled `ingest` runs prices, rates and the borrow snapshot without EDGAR (`ingest.session_edgar`, off by default); EDGAR (master, SEC forms, then `maintain --stage statements --max-minutes 30`) is the new `com.tradepartner.edgar` launchd job at 19:00, and the EDGAR-gap bar recovery now runs every evening (#4153).
