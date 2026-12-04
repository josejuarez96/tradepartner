- #3894 shadow management books: equal control, inverse-vol, fixed hold, stated-exit, each in its own jsonl; picks shadow --report gives paired daily differences (mean, SE); nightly step never fails
### Added
- `picks shadow --book <b> [--report]`: records-only shadow management books (equal control, inverse-vol, stated hold, stated sell condition) on the desk's own lists, each in its own file, with paired daily differences against the real book and the equal control (#3894)
