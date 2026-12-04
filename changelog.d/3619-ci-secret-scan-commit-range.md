- CI's secret scan now scans: pinned, checksum-checked gitleaks over each PR's commits and main's full history ([#3732](https://github.com/josejuarez96/tradepartner/pull/3732)).
### Fixed
- CI's secret scan scanned nothing: the pre-commit `gitleaks` hook reads staged files, and a CI checkout has none. `checks-fast` now runs gitleaks 8.21.2 (version and SHA-256 pinned) over the PR's commit range, a train's range over main, and main's full history, merge commits included, redacted (#3619).
