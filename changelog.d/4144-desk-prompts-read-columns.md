- Desk prompts (analyst-v8, skeptic-v7) stop listing pack columns; they read the pack's generated Columns section and use only filled columns (#4144)
### Changed
- desk-analyst (analyst-v8) and desk-skeptic (skeptic-v7) prompts and the desk runbook no longer name pack columns or their availability; they read the pack's Columns section, use only columns it shows as filled, and name the empty, off or stale ones they could not use (#4144).
