- Desk runs keep a per-run decision archive (transcripts, read filings, manifest of sha256s) under data/picks/<book>/archive/ (#3832).
### Added
- Desk decision archive: desk_run.sh writes data/picks/<book>/archive/<run_id>/ with both agents' stream-json transcripts, copies of every file read (content-addressed), the run's files and a sha256 manifest; a run is never overwritten.
