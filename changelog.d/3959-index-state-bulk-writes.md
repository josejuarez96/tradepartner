- perf(ingest): EDGAR index state tables (filers, pending, files) are written with set-based statements; only new or changed filers are written, so each seed quarter stops paying for every CIK ever seen (#3959)
### Changed
- The EDGAR index writes edgar_filers, filing_index_pending and edgar_index_files with set-based statements instead of one statement per row; the stored rows are unchanged and the seed resumes as before (#3959).
