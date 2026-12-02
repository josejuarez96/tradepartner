task: T424 (PR #3771)
- EDGAR ingest fences the CIKs of failing filings (filing rules) and commits the rest; outage rules still fail the run; [PR #3771](https://github.com/josejuarez96/tradepartner/pull/3771)
### Added
- EDGAR ingest: a filing-rule failure fences the failed accessions' CIKs and commits every other CIK; the run message names `edgar_fenced: N ciks, M accessions`; `edgar.fence_failed_filings=false` restores the refusal (#3550).
