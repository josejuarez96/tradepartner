- CI: a PR runs only the tests its diff maps to (core paths, ci:full and every push to main keep the full suite); ready_pr uses the same choice (#3795)
### Changed
- CI: a PR runs only the test files its diff maps to, in up to 10 'pytest-targeted' shards; core paths (config, store, execution, broker adapters, workflows, fixtures, conftest, deps), a wide or unmapped diff and the new 'ci:full' label run the full suite, as does every push to main; ready_pr labels drafts 'ci:run' (#3795)
