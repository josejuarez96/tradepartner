- Tests never load the real `.env`: a missing-file override plus a tripwire that fails any test reading the project `.env` by any route ([#3710](https://github.com/josejuarez96/tradepartner/pull/3710)).
### Fixed
- Tests could read the owner's real `.env` through a bare `Settings()`, a deleted override or the dashboard's `live_settings`; a session-wide override plus a read tripwire in `tests/conftest.py` now stop every route, and a child process started with its own `env` gets the override put back (#3623).
