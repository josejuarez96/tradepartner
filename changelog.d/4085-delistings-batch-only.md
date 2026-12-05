- #4085 (PR pending): a maintain batch stamps only the delisting accessions its CIKs list; on the full store 36 batches commit in 15 min (was 30+ min per batch).
### Fixed
- maintain: a batch's prepare no longer reads the stamps of every delisting CIK in the store; only accessions its own CIKs list (nightly unchanged) (#4085).
