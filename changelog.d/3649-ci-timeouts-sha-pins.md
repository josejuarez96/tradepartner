- Every CI job has a time limit and every action is pinned by commit SHA (dependabot parked, #3877) (#3649).
### Changed
- CI: every job is time-boxed (scope 10, checks-fast 20, checks 5, claims 10 minutes; pytest-shard keeps 45), and `actions/checkout` and `astral-sh/setup-uv` are pinned by commit SHA to the releases their major tags point at today (v4.4.0, v6.8.0) (#3649).
