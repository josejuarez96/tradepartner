- The desk pack follows up on #4160/#4136: a test runs the 13D staleness read with the SEC reader on, known_at dates are UTC, a flag with blank inputs reads EMPTY, and _source_states applies the #3864 clock-suspect override (#4163, #4143).
### Changed
- The desk pack's columns file marks a flag column EMPTY when its inputs are blank everywhere, so an uncomputed flag is unknown, not "not flagged" (#4143).
### Fixed
- The desk pack's 13D freshness read is covered with the SEC forms reader on, statement/filing known_at dates are UTC, and _source_states reads freshness through the as-of readers so a clock-suspect row reads at its later time (#4163, #4143).
