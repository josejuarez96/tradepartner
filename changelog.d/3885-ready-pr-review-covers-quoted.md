### Fixed
- `ready_pr.own_changes_since` unquotes a C-quoted `touched` path (git's octal/`\"`/`\\` escapes, UTF-8 bytes kept) before matching the raw `-z` diff, and counts a quoted path it cannot resolve as changed, so a change after a review stales it under (i2) (#3885).
