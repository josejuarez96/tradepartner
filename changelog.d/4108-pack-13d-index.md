- #4108 (PR pending): desk pack n_13d_90d counts 13D/13D/A from the filing index (skipping the submitting CIK's row) until parsed 13D rows land; a parsed accession counts for its parsed subjects only
### Added
- picks pack: n_13d_90d falls back to filing_index 13D/13D/A counts per subject company (the submitting CIK's row is skipped), keyed on acceptance by the as-of; a parsed accession counts for its parsed subjects only (#4108).
