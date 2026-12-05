- insert_listings reads stored rows once and writes in one statement (#4011)
### Added
- perf(ingest): insert_listings loads the latest stored row of every key in one query and bulk-writes the inserts; same rows, known_at and counts; a 150k-listing batch on 20M rows goes from about 46 minutes to 2 seconds
