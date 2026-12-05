- Final fetch pass: GC paused, first-known rows built without pytz (#4009)
### Added
- perf(ingest): the seed's final pass pauses the cyclic GC and reads first-known index rows as UTC without per-value pytz; output identical
