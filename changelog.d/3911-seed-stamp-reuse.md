- #3911: EDGAR stamping reuses a stamp another CIK of the batch holds for the same accession (seed owners/filers), refetching on conflict
### Fixed
- EDGAR stamping reuses an accession's stamp across the CIKs it is listed under, so the index seed stops fetching every Form 4 owner's submissions (#3911)
