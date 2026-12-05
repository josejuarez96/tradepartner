- #4120: a rename row on a bare id no longer gives its sibling class's ticker to the bare id (SLDP, CORZ); repair-resolution --securities-file scopes a duplicates-only repair (PR #4133)
### Fixed
- Resolver: a snapshot rename row on a bare id whose sibling class lists the ticker later is read as its symbol change, so one company-class gets one series (#4120); repair-resolution takes --securities-file for a scoped, duplicates-only run.
