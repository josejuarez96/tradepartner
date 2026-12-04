- EDGAR: one bad item (a timeout, a 5xx header, a malformed companyfacts/submissions answer) is counted and fenced, not a failed run (#3822, #3820 box 1)
### Fixed
- EDGAR ingest isolates one bad item (document, CIK submissions/companyfacts, SGML header) through one classifier and recorder; many failures or a streak still stop the run (#3822)
