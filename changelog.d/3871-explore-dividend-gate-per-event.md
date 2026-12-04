- #3871: explore event flags gate duplicate dividends as known at each event's close, not at the read limit; a later duplicate no longer changes an earlier flag (no change on the 12-03 store copy).
### Fixed
- Explore event flags: the reviewed-list dividend gate is applied as known at each event's close, so an equal-amount duplicate known later no longer unapplies an earlier event's dividend (#3871).
