- desk_run.sh stops at an unusable pack (stale prices or 0 eligible) before any agent runs.
### Fixed
- The desk runner stops after the pack, before any agent, with the usual alert and sealed archive, when the pack's latest price session is older than the list date's session or it has no eligible securities (#3991).
