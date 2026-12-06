- #3644: the EDGAR adapter reads the filing-date clock rule from the leaf store/sec_clock.py; importing it no longer loads health, ingest or backfill.
### Changed
- adapters/edgar_source.py imports EDGAR_FILING_DATE_CUTOFF and clock_suspect from store.sec_clock (one definition, which health re-exports), so the adapter no longer imports health and the adapter-to-ingest import cycle is gone; the #3597 layering baseline swaps the fixed edgar_source to health edge for edgar_source to store.sec_clock (#3644).
