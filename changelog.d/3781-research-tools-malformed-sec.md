- Analyst filing: malformed SEC page is a clean logged error; older-page walk capped
### Fixed
- research_tools: a malformed SEC submissions page raises ResearchToolError (logged, nonzero exit) instead of an unlogged IndexError/TypeError; _find_filing fetches at most MAX_OLDER_PAGES (50) older pages on a miss (#3781)
