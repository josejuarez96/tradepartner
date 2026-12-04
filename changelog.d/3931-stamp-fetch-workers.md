- #3931: EDGAR stamping fetches submissions and the first SGML anchor header on edgar.stamp_fetch_workers threads (default 4), answers taken in order on the main thread
### Changed
- EDGAR stamping (the index seed and nightly) runs its submissions and anchor-header fetches on up to edgar.stamp_fetch_workers threads under the one 9/s limiter (#3931)
