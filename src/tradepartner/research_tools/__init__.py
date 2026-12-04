"""Read-only research commands for an LLM analyst (`tradepartner analyst ...`).

Each function fetches one primary source (EDGAR, Alpaca data, FRED) through the
existing raw adapters and returns bounded, cleaned plain text. Boundaries, held by
tests:

- data keys only: nothing here imports the broker, execution or trading modules;
- no URL ever comes from an argument: only tickers, accessions, series ids and dates
  (validated here) reach an adapter, which builds its own fixed URL;
- fetched text is untrusted third-party content: HTML and scripts are stripped,
  control characters removed, every field and the whole output are bounded, and every
  output starts with `text.MARKER`;
- nothing writes to the store; the only write is one append-only line per call in the
  research log (`log.py`).
"""

from tradepartner.research_tools.log import append as append_log
from tradepartner.research_tools.log import append_quietly as append_log_quietly
from tradepartner.research_tools.log import log_path
from tradepartner.research_tools.tools import (
    ResearchToolError,
    ToolResult,
    filing,
    filings,
    news,
    quote,
    render,
    search,
    series,
    validate_run_id,
)

__all__ = [
    "ResearchToolError",
    "ToolResult",
    "append_log",
    "append_log_quietly",
    "filing",
    "filings",
    "log_path",
    "news",
    "quote",
    "render",
    "search",
    "series",
    "validate_run_id",
]
