- #4127 repair-resolution copies an old id's dividends and splits to its repair successor, as bars (#3474); #4101 rehearsal: 9 moved, 1 duplicate, 0 lost (PR #4154)
### Fixed
- `repair-resolution` moves an old id's splits and dividends to its `<cik>@<date>` repair successor, as it moves bars, when no other issuer holds the ticker and the successor lacks the identity; they were retracted onto no id (#4127).
