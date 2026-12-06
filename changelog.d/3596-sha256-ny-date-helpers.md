- One file SHA-256 helper (store/hashing.py) replaces six copies; timeutil.ny_date and NEW_YORK replace restamp_precheck's New York date copy (#3596).
### Added
- timeutil.ny_date(instant) and timeutil.NEW_YORK; store/hashing.file_sha256 (streams 1 MiB chunks). (#3596)
### Changed
- Six file SHA-256 helpers now call store.hashing.file_sha256; restamp_precheck uses timeutil.ny_date and NEW_YORK. Digests unchanged. (#3596)
