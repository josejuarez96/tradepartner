- Store-wide as-of reads keep a forked predecessor under its own id with a counted warning; scoped spin-off reads refuse a forked child (#3368, PR #4022)
### Fixed
- A store-wide as-of read no longer files a forked predecessor under an arbitrary successor, and a scoped spin-off read refuses a forked child (#3368).
