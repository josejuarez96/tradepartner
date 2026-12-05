- bulk companyfacts zip opened once per adapter, not per CIK (#4027, PR #4040)
### Changed
- EdgarFilingSource keeps one companyfacts.zip handle (reopened if the file's mtime or size changes, closed on close/release_index, reads under a lock): 5k-member zip 25.4 ms/CIK -> 0.04 ms/CIK
