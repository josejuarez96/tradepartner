- #3542 Alpaca bars/actions batches and FRED 429 retry transient errors with config backoff (PR #4211)
### Fixed
- Alpaca daily-bar and corporate-action batches retry connection errors, timeouts, HTTP 429 and 5xx (alpaca.fetch_max_attempts, fetch_backoff_seconds); FRED retries 429 (#3542)
