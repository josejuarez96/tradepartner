- A PreToolUse hook refuses --no-verify, force pushes, pushes to main and gh pr merge --admin wherever they sit in a command; settings deny --admin outright ([#3321](https://github.com/josejuarez96/tradepartner/issues/3321))
### Fixed
- `.claude/settings.json` denies were prefix matches, so `git commit -m x --no-verify` and `git push -u origin main` ran unprompted; `scripts/hooks/deny_flags.py` now refuses them, force pushes and `gh pr merge --admin` anywhere in a command, and `--admin` is denied, not asked (#3321)
