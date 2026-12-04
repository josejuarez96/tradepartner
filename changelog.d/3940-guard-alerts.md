- #3940: pick-book guard events and failed desk runs alert; the nightly marks an engaged switch ATTENTION and a swallowed journal error FAILED; health --check reads open alerts, the nightly and the switches.
### Fixed
- Pick-book kill-switch engagements, stops, resumes and liquidations now raise a `pick_guard` alert; failed desk runs raise `run_failed` via `discovery alert desk`; `discovery nightly`/`status` report an engaged switch as ATTENTION and a swallowed journal error as FAILED; `health --check` fails on `open_alerts`, `nightly_not_ok` and `pick_switch_engaged` (#3940).
