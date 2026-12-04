- deny-flags hook: parse-error fallback is linear, a size and time cap fails closed, and `git push --repo=... main` is refused (#3883).
### Fixed
- The deny-flags hook no longer takes quadratic time on a command it cannot parse (13.4 s at 3000 lines, past the hook timeout, which lets the command through); it refuses commands over 100,000 characters or 3 s of analysis, and refuses `git push --repo=<remote> main` (#3883).
