### Fixed
- edgar: a cached quarterly index with no `.validators.json` sidecar is an unknown validator, so `--rebuild-index` refetches it (a full GET when it has no validator to send) instead of crashing (#3908).
