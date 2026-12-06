- Named --fill-holes fetches session-level hole spans per security, not 133 months; MGEE 2026-02-27 gained on a clone (#4218)
### Fixed
- A named `--fill-holes --security` run judges holes per session on the trading calendar and fetches one request per hole span (a one-session gap inside a month with bars counts), not every month of history; the run reports the spans fetched (#4218).
