- #4104: Form 25s whose class title missed now end the issuer's one equity line; Q-symbol moves end the exchange line; paired 8-A transfers keep the line live on its new venue (#4114); scoped backfill command
### Added
- `python -m tradepartner.ingest_delisting_backfill`: a resumable, bounded backfill of missing Form 25 rows and past exchange transfers (#4104).
### Fixed
- A Form 25 whose class title the matching rules could not place now ends the issuer's only equity class on that exchange (never for notes, preferred, warrants, units or after a re-registration); a move to a Q symbol ends the exchange listing; a Form 25 paired with an 8-A12B/8-A12G naming another exchange writes the new-venue listing instead of reading as a delisting (#4104, #4114).
