"""Tests for the health_reports split (#3657)."""

import ast
from pathlib import Path

import tradepartner.health as health
import tradepartner.health_reports as health_reports

# The 42 names that were moved from health.py to health_reports.py
MOVED_NAMES = [
    # constants
    "COVERAGE_REFERENCE_NAMES",
    "INDEX_MEMBERS_MISSING",
    "STORE_STALE",
    "FIGI_TYPES_DISAGREEMENTS",
    "FIGI_IDENTITY_DISAGREEMENTS",
    "_SPLICED_SCHEMA",
    "_DUPLICATE_DIVIDENDS_SCHEMA",
    "INGEST_TIME_ET",
    "_ET",
    # dataclasses
    "IngestStatus",
    "Coverage",
    "BarGaps",
    "Unclassifiable",
    "StaticReliance",
    "DelistedNames",
    "ListedWithoutBars",
    "SplicedSeries",
    "PriceJumps",
    "SharesOutliers",
    "SharesCapJumps",
    "AcceptedSameDayPairs",
    "StatementCoverage",
    "StatementFacts",
    "FilingEvents",
    "IncrementalEdgar",
    "Form4Compare",
    "RateSeriesHealth",
    "RatesHealth",
    "BorrowHealth",
    "MergersHealth",
    "DelistingReasonsHealth",
    "FigiTypes",
    "FigiIdentity",
    "IndexMembersCheck",
    "CoverageReference",
    "IntegrityCheck",
    "FilenameListings",
    "DuplicateDividends",
    "SuccessorChains",
    "HealthReport",
    "SourceFreshness",
    # functions
    "stale_sessions",
    "stale_gap_expected",
]


def test_health_re_exports_every_moved_name():
    """Each moved name is re-exported from health and identical to health_reports."""
    for name in MOVED_NAMES:
        health_obj = getattr(health, name)
        health_reports_obj = getattr(health_reports, name)
        msg = f"{name}: health.{name} is not health_reports.{name}"
        assert health_obj is health_reports_obj, msg


def test_health_reports_does_not_import_health():
    """health_reports.py does not import tradepartner.health."""
    path = Path(health_reports.__file__)
    source = path.read_text()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("tradepartner.health"), (
                    f"health_reports.py imports {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "tradepartner.health", (
                "health_reports.py imports from tradepartner.health"
            )
            if node.module and node.module.startswith("tradepartner.health."):
                raise AssertionError(f"health_reports.py imports from {node.module}")
