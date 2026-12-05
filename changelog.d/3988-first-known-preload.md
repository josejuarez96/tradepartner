- Seed final fetch pass preloads first-known index rows in one scan (#3988, PR #3989)
### Added
- perf(ingest): the fetch pass reads first-known filing_index rows for all master CIKs in one query instead of one scan per non-issuer CIK; results identical
