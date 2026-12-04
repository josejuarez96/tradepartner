- Ingest: 13D fetch and write moved to a final locked sec_forms chunk after prices and FRED; a failed or locked chunk never blocks them (#3949, #3888 part a).
### Fixed
- Prices and FRED no longer wait on the SEC 13D fetch; 13D rows land even when the EDGAR chunk fails, and a file lock keeps --sec-forms-only and the nightly chunk apart (#3949).
