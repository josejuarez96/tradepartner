- #4082: a failed FSN refresh in maintain (first or on a renewed adapter) stops the run failed/locked with a closing row, not a traceback.
### Fixed
- maintain: a failed FSN refresh stops the run with a status, message and closing row instead of a traceback; committed batches stay and a rerun resumes (#4082).
