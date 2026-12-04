- EDGAR retries 500/502/504; a persistent 5xx is a per-document failure; Form 25 documents before 2015 are no longer fetched (PR #3821, #3814)
### Added
- EDGAR: 500/502/504 are retried like 503 and a 5xx that outlasts the retries is recorded as a per-document failure instead of failing the run; new edgar.delisting_documents_since (2015-01-01) stops fetching pre-2015 Form 25 documents.
