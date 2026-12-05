- #4100: reused-ticker bars on delisted lines (GRIN, RVI, ARYA, BIOT, NHIC; 931 rows) came in before their Form 25 rows; rule 7 already refuses them; tests pin it; repair-bars proved on a clone (931 -> 34, TTSH left to #4101)
### Fixed
- Tests pin that a reused ticker's bars after a known Form 25's effective day resolve to nobody, and the repair-bars step that retracts the 931 stored rows (#4100).
