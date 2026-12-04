- Ingest: FRED rates now run whatever EDGAR's or Alpaca's status, bar a locked store, so a failed data source no longer freezes rates (#3552)
### Fixed
- Under `source=all` FRED rates run when every earlier source but a locked store fails, while the run's exit status still fails on a failed source.
