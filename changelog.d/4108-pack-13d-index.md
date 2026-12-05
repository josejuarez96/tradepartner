- #4108 (PR pending): desk pack n_13d_90d counts 13D/13D/A from the filing index (subject rows only) until parsed 13D rows land; parsed rows win per company
### Added
- picks pack: n_13d_90d falls back to filing_index 13D/13D/A counts per subject company (the submitting CIK's row is skipped), keyed on acceptance by the as-of; parsed rows win where a company has them (#4108).
