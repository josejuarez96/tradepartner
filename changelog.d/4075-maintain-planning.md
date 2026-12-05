- #4075: maintain planning on the 340k-CIK clone 1,307 s to ~230 s (predicted rows one grouped read, 1,122 s to 0.4 s; shared accessions 5.2 s to 0.7 s); every read hold under 2.4 s
### Fixed
- `tradepartner maintain` plans in minutes on the full store: predicted rows are one grouped read, not one table scan per 2,000-CIK slice, and the co-registrant read narrows to candidate accessions first (#4075)
