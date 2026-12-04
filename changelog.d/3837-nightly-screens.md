- discovery nightly runs every configured screen for the latest session and flags a damaged fills.jsonl as ATTENTION
### Fixed
- discovery nightly's screens step runs each DISCOVERY_SCREENS file through `discovery screen` for the latest session (a failed screen fails the step); a reconcile row carrying `fills_store` (#3836) is an ATTENTION item naming the book in `discovery status` and the nightly
