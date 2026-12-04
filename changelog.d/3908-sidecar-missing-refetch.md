### Fixed
- edgar: a cached quarterly index with no `.validators.json` sidecar is an unknown validator, so `--rebuild-index` refetches it (conditional GET) instead of crashing (#3908).
