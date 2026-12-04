- #3843 `picks run` with no paper keys prints one refusal line naming the variables; the seed screen is pre-registered (PR #TBD)
### Fixed
- `picks run` on a book with no paper key pair prints one refusal line naming the two variables to set, not an `AlpacaPaperCredentialsError` traceback; `decline-63-seed.toml` carries `question_id`, `expected_sign` and `proposer` so `explore run` loads it (#3843)
