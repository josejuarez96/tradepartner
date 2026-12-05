- #3541 `repair-resolution --security ID` (repeatable) judges only the named ids' keys; rehearsed #4101 on a store copy: old_id_bars_after_successor 8,013 -> 0 (PR #4128)
### Added
- `repair-resolution --security ID` (repeatable) limits the judged bars and actions to the named securities; unknown ids are refused and the scope is printed in the summary, run row and retraction reasons (#3541).
