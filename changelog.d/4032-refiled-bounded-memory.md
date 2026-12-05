- Seed final pass: _add_rows loads stored history 100 securities at a time (peak RSS 3.6 GB -> 0.8 GB on 3.2M facts); part of #4028, closes #4032 (PR #4033)
### Changed
- Ingest: `_add_rows` loads stored history per batch of 100 securities, so the seed's final-pass facts write no longer scales in memory with the whole facts history (#4028, part 1).
