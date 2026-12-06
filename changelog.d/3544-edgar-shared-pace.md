- EDGAR request pace is shared across processes through one machine-wide flock file (#3544).
### Fixed
- EDGAR fetchers in separate processes and worktrees now keep one 9 req/s pace together (flock stamp file under ~/.cache/tradepartner), not one each (#3544).
