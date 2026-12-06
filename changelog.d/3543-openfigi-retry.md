- OpenFIGI mapping retries transient errors and keeps finished batches; a partial run writes the prefix and ends partial (#3543, PR #4212).
### Fixed
- OpenFIGI mapping retries transport errors, 5xx and 429 per batch, and a failed run keeps the batches already fetched instead of writing nothing (#3543).
