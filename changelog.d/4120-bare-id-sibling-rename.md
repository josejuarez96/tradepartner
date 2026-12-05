- #4120: a rename row on a bare id no longer gives its sibling class's ticker to the bare id (SLDP, CORZ and 101 more); the 06:07 duplicates go by repair-bars (PR #4133)
### Fixed
- Resolver: a snapshot rename row on a bare id whose sibling class lists the ticker later is read as its symbol change, so one company-class gets one series (#4120).
