#!/usr/bin/env python3
"""Bring a PR up to date and mark it ready, the same way for every team.

One command replaces the by-hand checklist in ``docs/ways-of-working/git-workflow.md``
("Before marking a PR ready for review"). It never merges the PR; the owner does that.

Steps, in order (each one stops the run with a reason on failure):

1. The PR's branch is checked out here and the working tree is clean.
2. ``git fetch`` then ``git merge origin/main`` (a merge, not a rebase: no force-push, and
   the squash merge flattens it anyway), with diff3 conflict markers. A conflict is resolved
   automatically **only** when every conflicted file is ``docs/STATUS.md`` or
   ``CHANGELOG.md`` and every conflict block is a pure insertion at one spot: the base
   section is empty and both sides hold only list bullets. Both sides are kept, ``main``'s
   first. Anything else (a line one side deleted or edited) aborts the merge and reports.
3. Fragment check (``scripts/fragments.py check``); the branch's issue has its fragment
   (``changelog.d/<issue>-<slug>.md``, or the pre-#351 ``docs/status.d/`` one); and the PR
   adds no bullets to the shared lists ("## Recently done" in ``STATUS.md``,
   "[Unreleased]" in ``CHANGELOG.md``) unless
   it is a fold (it also deletes fragment files) or ``--allow-shared-files`` was given.
   Other STATUS sections ("Blocked", "Decisions needed") may be edited freely. The PR
   ticks no plan box in ``docs/plans/`` (a fold may), and when the branch's issue carries
   a ``task:Tn`` label its fragment holds ``task: Tn (PR #<this PR>)``: the fold ticks and
   collapses the line after merge (#2280). A PR touching ``docs/research/exam-ledger.toml``
   passes T381b's ``check_append_only`` against ``origin/main``'s copy, whatever the flags
   (#3147).
4. Local checks: ruff check, ruff format --check, mypy, the fragment check and
   ``tests/test_docs_budget.py`` always, plus the whole-tree static invariant tests
   (``STATIC_INVARIANT_TESTS``, ``-n 2``, ~25 s, #2367). No other local pytest by default:
   CI runs the tests the diff maps to (``ci_scope``: ``targeted_tests`` plus the static
   checks) on a diff that touches code, tests, scripts, dependencies or CI (``src/``,
   ``tests/``, ``scripts/``, ``.github/``, ``pyproject.toml``, ``uv.lock``,
   ``.python-version``; ``--tests-needed``), the full suite when it touches a core path
   (``CORE_PATHS``) or the mapping is unclear, and the full suite on every push to main
   (#3795). ``--tests`` runs the same mapped files locally, or the full suite when the
   mapping is unclear (#456); ``--full-tests`` runs the full suite locally; ``--no-tests``
   skips it. ``--ci-scope`` prints CI's choice for paths on stdin.
5. The PR body has no unticked template boxes and says ``Closes #<issue>`` for the branch's
   issue. Every specialist review the touched paths require (``quant-auditor``,
   ``safety-reviewer``) has a verdict line in a PR **comment** (not the body, which carries
   the template's own wording), and the latest one is ``quant-auditor: PASS``. A
   ``PASS WITH FIXES`` needs a re-review after the fixes that posts ``PASS``.
6. Push, wait for CI on **that exact commit**, then ``gh pr ready``. A draft PR's own CI
   runs ``checks-fast`` only (#1192) and never reports the required ``checks``, so for a
   draft this step, once the PR's head is the pushed commit, adds the ``ci:run`` label:
   the label's run tests that head like a ready PR's (superseding the push's draft run),
   and the PR is marked ready only once a ``checks`` on this commit is green. Marking
   ready does not start another run. A PR's CI runs only the tests its diff maps to
   (``ci_scope``), the full suite on a core path (``CORE_PATHS``) or with the ``ci:full``
   label (#3795).

Usage::

    uv run python scripts/ready_pr.py 69
    uv run python scripts/ready_pr.py 69 --dry-run            # stop before pushing
    uv run python scripts/ready_pr.py 70 --allow-shared-files # process PRs only
    uv run python scripts/ready_pr.py 69 --tests              # force local pytest
    uv run python scripts/ready_pr.py 69 --full-tests         # full suite, not targeted
    git diff --name-only origin/main...HEAD | python3 scripts/ready_pr.py --tests-needed
                                                   # prints yes/no
    git diff --name-only origin/main...HEAD | python3 scripts/ready_pr.py --ci-scope
                                                   # CI's choice: none | full | files + paths
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

MAIN_REF = "origin/main"
SHARED_FILES = ("docs/STATUS.md", "CHANGELOG.md")
BULLET_RE = re.compile(r"^- \S")
UNCHECKED_RE = re.compile(r"^\s*- \[ \] (.*)$", re.MULTILINE)
# The PR template's reviewer line, the only box ready_pr ticks itself (#1823).
REVIEWER_BOX_PREFIX = "The reviewers `scripts/ready_pr.py` requires"
CLOSES_RE = re.compile(r"\b(?:closes|fixes|resolves)\s+#(\d+)", re.IGNORECASE)
BRANCH_ISSUE_RE = re.compile(r"^[a-z]+/(\d+)-")
CONFLICT_RE = re.compile(
    r"^<{7}[^\n]*\n(?P<ours>.*?)(?:^\|{7}[^\n]*\n(?P<base>.*?))?^={7}\n(?P<theirs>.*?)^>{7}[^\n]*\n",
    re.MULTILINE | re.DOTALL,
)
VERDICT_RE = re.compile(
    r"\A[ \t]*(?P<agent>quant-auditor|safety-reviewer):(?P<verdict>[^\r\n]*)",
    re.IGNORECASE,
)
CREDENTIAL_IN_URL_RE = re.compile(r"://[^/@\s]+@")
#: The jobs that fan out over a matrix (`.github/workflows/ci.yml`'s `pytest-shard`).
#: Only these carry a ` (<index>)` suffix GitHub may strip; a non-matrix job named
#: `foo (2)` is a job of its own, never a child of `foo`.
MATRIX_JOBS: Final = frozenset({"pytest-shard", "pytest-targeted"})
#: A matrix child's index as GitHub renders it (`pytest-shard (3)`). Wider than a single
#: integer so a second matrix key or a string shard name still strips.
MATRIX_SUFFIX_RE = re.compile(r" \([^)]*\)$")
STATUS_LIST = "## Recently done"
CHANGELOG_LIST = "## [Unreleased]"
FRAGMENT_DIRS = ("docs/status.d/", "changelog.d/")
PLANS_PREFIX = "docs/plans/"
#: The exam ledger (ADR 0016 amendment 2026-11-07, rule 3): class B whatever its path
#: (`merge_train.CLASS_B_PATHS`), and every PR touching it passes T381b's
#: `check_append_only` against `origin/main`'s copy (#3147).
EXAM_LEDGER = "docs/research/exam-ledger.toml"
# A fragment's plan-task line (#2280), the shape scripts/fragments.py writes (TASK_LINE_RE).
FRAGMENT_TASK_RE = re.compile(r"^task: (?P<id>T\d+[a-z]?\d?) \(PR #(?P<pr>\d+)\)$")
PLAN_BOX_RE = re.compile(r"^- \[(?P<done>[ x])\] \*\*(?P<id>T\d+[a-z]?\d?)[ :]")
TASK_LABEL_PREFIX = "task:"

# Paths that require a specialist review before the PR is ready. The plan's per-task
# "Review:" field (docs/plans/*.md) is the authority; these prefixes mirror it plus the
# CLAUDE.md rule (data/backtests/signals -> quant-auditor; broker/orders/secrets/LLM inputs
# -> safety-reviewer). Modules that do not exist yet are listed so the rule is right when
# they appear; tests/test_ready_pr.py names them in PLANNED_PREFIXES and fails on any other
# prefix missing from the tree, so a rename cannot silently disable the gate.
# Widening a list needs no review; shrinking one is a safety-reviewer change.
QUANT_AUDITOR = "quant-auditor"
SAFETY_REVIEWER = "safety-reviewer"
QUANT_PREFIXES = (
    "src/tradepartner/picks/",
    "src/tradepartner/discovery/",
    "src/tradepartner/store/",
    "src/tradepartner/adapters/prices",
    "src/tradepartner/adapters/filings",
    "src/tradepartner/adapters/fixture_",
    "src/tradepartner/adapters/alpaca_prices",
    "src/tradepartner/adapters/edgar",
    "src/tradepartner/calendar.py",
    "src/tradepartner/config",
    "src/tradepartner/timeutil.py",
    "src/tradepartner/universe.py",
    "src/tradepartner/gap.py",
    "src/tradepartner/ingest",
    "src/tradepartner/backfill.py",
    "src/tradepartner/health",
    "src/tradepartner/diskfloor.py",
    "src/tradepartner/netwait.py",
    # the data adapters the first lists missed (#3319)
    "src/tradepartner/adapters/accession_rows.py",
    "src/tradepartner/adapters/borrow.py",
    "src/tradepartner/adapters/daily_index.py",
    "src/tradepartner/adapters/form4_",
    "src/tradepartner/adapters/fred_",
    "src/tradepartner/adapters/index_reconcile.py",
    "src/tradepartner/adapters/openfigi",
    "src/tradepartner/adapters/rates.py",
    "src/tradepartner/adapters/stamp_",
    "src/tradepartner/corpus/",
    # the research package: event studies, gates and the labeling job (#3319)
    "src/tradepartner/research/",
    # the exploratory event command reads the as-of readers and the holdout line (#3768)
    "src/tradepartner/explore/",
    # screens and the control book's list read the same readers and feed a pick book (#3801)
    "src/tradepartner/discovery/",
    # store repairs and retractions rewrite stored facts (#3319)
    "src/tradepartner/repair",
    "src/tradepartner/retract.py",
    "src/tradepartner/action_retract.py",
    "src/tradepartner/close_gap.py",
    "src/tradepartner/backtest/",
    "src/tradepartner/execution/",
    # the Lab page's child-process modules register and run hypotheses (#2304)
    "src/tradepartner/dashboard/lab_",
    "scripts/make_fixture_universe.py",
    "tests/lookahead/",
    "tests/fixtures/universe/",
)
SAFETY_PREFIXES = (
    "src/tradepartner/picks/",
    "src/tradepartner/discovery/",
    "src/tradepartner/adapters/broker",
    "src/tradepartner/adapters/fake_broker",
    "src/tradepartner/adapters/alpaca_raw",
    "src/tradepartner/adapters/alpaca_trading_raw",
    "src/tradepartner/adapters/alpaca_broker",
    "src/tradepartner/adapters/edgar_raw",
    "src/tradepartner/adapters/alpaca_prices",
    "src/tradepartner/adapters/edgar.py",
    "src/tradepartner/cli_record.py",
    "src/tradepartner/cli",
    # the exit codes the scheduled jobs and the wrapper act on (#3651)
    "src/tradepartner/exit_codes.py",
    "src/tradepartner/config",
    "src/tradepartner/ingest",
    "src/tradepartner/progress.py",
    "src/tradepartner/execution/",
    "src/tradepartner/errors.py",
    "src/tradepartner/llm/",
    # read-only research commands whose fetched text reaches an LLM analyst
    "src/tradepartner/research_tools/",
    # the real LLM input path: Claude calls and the spend ceiling (#3319)
    "src/tradepartner/research/labeling/",
    # the off-Mac ping sends to a URL kept in config
    "src/tradepartner/heartbeat.py",
    # the health rules for open alerts and the nightly outcome (#3940)
    "src/tradepartner/ops_health.py",
    # modules that unwrap a secret (#3319 safety review)
    "src/tradepartner/research/models.py",
    "src/tradepartner/adapters/fred_raw.py",
    "src/tradepartner/adapters/openfigi_raw.py",
    "src/tradepartner/store/raw_arch",
    # runs the override write and the localhost bind check
    "src/tradepartner/dashboard/app.py",
    # the dashboard kill-switch pages and override test (#773, #2337)
    "src/tradepartner/dashboard/book_page.py",
    # moved from execution/, where it was safety-reviewed; the move keeps that (#3659)
    "src/tradepartner/dashboard/home_view.py",
    "src/tradepartner/dashboard/override_page.py",
    "tests/dashboard/test_override_page.py",
    # the dashboard's child-process modules: book actions and the Lab (#2304)
    "src/tradepartner/dashboard/book_actions.py",
    "src/tradepartner/dashboard/lab_",
    "scripts/ready_pr.py",
    "tests/test_ready_pr.py",
    "scripts/fragments.py",
    "scripts/no_push_to_main.sh",
    # the PreToolUse hook that refuses --no-verify, force pushes and --admin merges (#3321)
    "scripts/hooks/",
    "tests/test_deny_flags.py",
    "scripts/merge_train.py",
    "tests/test_merge_train.py",
    "scripts/ci_tested_tree.py",
    "tests/test_ci_tested_tree.py",
    ".github/workflows/",
    ".github/rulesets/",
    ".claude/agents/",
    ".claude/skills/",
    "tests/fixtures/alpaca/",
    "tests/fixtures/edgar/",
    "docs/runbooks/",
    "docs/ways-of-working/procedures/",
    ".env.example",
    ".claude/settings.json",
    ".pre-commit-config.yaml",
    "pyproject.toml",
    "uv.lock",
)
# src files that need no specialist review, listed on purpose (#3319). Any other
# `src/**/*.py` must match a prefix above (tests/test_ready_pr.py), so a new module is
# reviewed by default and exempting one is a visible edit here. Package markers and the
# dashboard's read-only display pages only.
NO_REVIEW_PATHS = (
    "src/tradepartner/__init__.py",
    "src/tradepartner/adapters/__init__.py",
    "src/tradepartner/dashboard/__init__.py",
    "src/tradepartner/dashboard/backtest_page.py",
    "src/tradepartner/dashboard/desk_data.py",
    "src/tradepartner/dashboard/desk_page.py",
    "src/tradepartner/dashboard/header.py",
    "src/tradepartner/dashboard/health_page.py",
    "src/tradepartner/dashboard/home_page.py",
    "src/tradepartner/dashboard/ops_page.py",
    "src/tradepartner/dashboard/performance_page.py",
    "src/tradepartner/dashboard/research_page.py",
    "src/tradepartner/dashboard/theme.py",
    "src/tradepartner/dashboard/trades_page.py",
    "src/tradepartner/dashboard/trials_page.py",
)
LOCAL_CHECKS: tuple[tuple[str, ...], ...] = (
    ("uv", "run", "ruff", "check", "."),
    ("uv", "run", "ruff", "format", "--check", "."),
    ("uv", "run", "mypy"),
    ("uv", "run", "python", "scripts/fragments.py", "check"),
    ("uv", "run", "pytest", "-q", "tests/test_docs_budget.py"),
)
PYTEST_CHECK: tuple[str, ...] = ("uv", "run", "pytest", "-q")
# Whole-tree static invariant tests (#2367): any diff can break them, a local run takes
# ~25 s, and they were 12 of 38 CI shard failures in one week. They run on every
# ready_pr run, before the push, whatever the diff touches or --tests says.
STATIC_INVARIANT_TESTS: tuple[str, ...] = (
    "tests/execution/test_boundaries.py",
    "tests/execution/test_sdk_boundary.py",
    "tests/test_no_forbidden_imports.py",
    "tests/test_no_literals.py",
    # Built in two parts: that file's own scan flags any module spelling the guarded flag's
    # name in a string, and scripts/ is scanned.
    "tests/execution/test_accept_" + "rejections_boundary.py",
    "tests/execution/test_marks.py::test_module_has_no_write_statements",
    "tests/dashboard/test_app.py::test_dashboard_modules_never_open_a_store_connection_or_write",
    "tests/execution/test_missing_candidate_bar.py::test_reason_and_alert_kind_are_declared",
)
STATIC_INVARIANT_CHECK: tuple[str, ...] = (*PYTEST_CHECK, "-n", "2", *STATIC_INVARIANT_TESTS)
# The full suite runs in parallel when pytest-xdist is installed (#581), as CI does. xdist
# workers each get their own subdirectory of any --basetemp, so that flag still works.
XDIST_ARGS: tuple[str, ...] = ("-n", "auto")
# Targeted local pytest (#456): the tests a diff maps to, or the full suite when the mapping
# is unclear. CI always runs the full suite, so a miss here is caught there, later.
FULL_SUITE_FILES = ("pyproject.toml", "uv.lock", ".python-version")
# Core paths (#3795): a PR touching any of these runs the full suite in CI, whatever imports
# them, because an error there can break tests that never name the module (config, the store
# schema and readers, order and broker code, time and calendar). Matched by prefix, so
# ``config`` covers config.py and config_*.py. ONE list: CI's `scope` job and ready_pr's
# local choice both read it (``targeted_tests``).
# A targeted CI run spreads its files over ceil(files / TARGET_FILES_PER_SHARD) shards, at most
# CI_SHARDS (measured 2026-12-03: a full run is ~455 files in 10 shards of 17-28 min, so ~8
# files is a few minutes of tests). Past MAX_TARGETED_FILES the mapping is so wide (a module
# most of the suite imports) that the full suite is the honest run.
TARGET_FILES_PER_SHARD = 8
MAX_TARGETED_FILES = 250
CI_SHARDS = 10
CORE_PATHS: tuple[str, ...] = (
    "src/tradepartner/config",
    "src/tradepartner/store/",
    "src/tradepartner/execution/",
    "src/tradepartner/adapters/broker",
    "src/tradepartner/adapters/alpaca_",
    "src/tradepartner/adapters/fake_broker.py",
    # the pick book's order path, kill switch and reconcile (safety review of #3795)
    "src/tradepartner/picks/commands.py",
    "src/tradepartner/picks/guard",
    "src/tradepartner/picks/reconcile.py",
    "src/tradepartner/picks/rules.py",
    "src/tradepartner/dashboard/book_actions.py",
    "src/tradepartner/dashboard/book_page.py",
    "src/tradepartner/dashboard/override_page.py",
    "src/tradepartner/timeutil.py",
    "src/tradepartner/calendar.py",
    "src/tradepartner/errors.py",
    "tests/fixtures/",
    ".github/workflows/",
    ".streamlit/",
)
DOCS_BUDGET_TEST = "tests/test_docs_budget.py"
# Static checks that scan a whole subtree: any change under the prefix can fail them.
TREE_SCAN_TESTS: dict[str, tuple[str, ...]] = {
    "src/": (
        "tests/execution/test_boundaries.py",
        "tests/execution/test_sdk_boundary.py",
        "tests/test_no_forbidden_imports.py",
        "tests/test_no_literals.py",
    ),
    "src/tradepartner/backtest/": ("tests/backtest/test_store_provider.py",),
}
# A diff touching any of these runs pytest, locally and in CI on a PR; anything else skips it
# (pushes to main always run the full suite). `.streamlit/` is the dashboard's config, which
# its tests read (#3222); ci_tested_tree.py's DASHBOARD_TEST_PREFIXES also lists it.
TEST_TRIGGER_PREFIXES = ("src/", "tests/", "scripts/", ".github/", ".streamlit/")
TEST_TRIGGER_FILES = ("pyproject.toml", "uv.lock", ".python-version")
# A CI run with the full suite takes 24-34 min; a shorter default loops (each timeout
# re-merges main and starts a new run).
CI_TIMEOUT_S = 45 * 60
# Per-checkout fixed pytest basetemp (gitignored): default pytest dirs collide across
# checkouts and fill the disk, so ready_pr sets one itself when the caller did not.
BASETEMP_DIR = ".pytest-tmp"
# `ci:run` makes CI run the pytest shards on a draft (ready_pr adds it); `ci:full` also forces
# the whole suite on a PR (#3795: a PR otherwise runs only the tests its diff maps to).
RUN_CI_LABEL = "ci:run"
FULL_CI_LABEL = "ci:full"
# After re-triggering a cancelled full run, the rollup still shows the old cancelled run
# until the new one reports; tolerate that this long before calling it cancelled again.
RETRIGGER_GRACE_S = 300
DRAFT_CHECKS = "checks (draft, no shards)"
CI_POLL_S = 20


class ReadyError(RuntimeError):
    """The PR is not ready; the message says what to do."""


@dataclass(frozen=True)
class Pr:
    number: int
    branch: str
    base: str
    draft: bool
    body: str
    comments: tuple[str, ...]
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class CheckRun:
    name: str
    status: str  # COMPLETED | IN_PROGRESS | QUEUED | ...
    conclusion: str  # SUCCESS | FAILURE | ... | "" while running
    run_id: int = 0  # workflow run id (from the details URL); 0 when unknown
    started_at: str = ""  # ISO-8601 UTC start time; "" when unknown


@dataclass(frozen=True)
class HeadChecks:
    sha: str
    runs: tuple[CheckRun, ...]


class Runner(Protocol):
    """Everything that touches git, gh or the shell. Faked in tests."""

    def git(self, *args: str) -> str: ...
    def git_ok(self, *args: str) -> bool: ...
    def run_check(self, cmd: Sequence[str]) -> bool: ...
    def read(self, path: str) -> str: ...
    def write(self, path: str, text: str) -> None: ...
    def pr(self, number: int) -> Pr: ...
    def edit_body(self, number: int, body: str) -> None: ...
    def issue_labels(self, number: int) -> tuple[str, ...]: ...
    def head_checks(self, number: int) -> HeadChecks: ...
    def mark_ready(self, number: int) -> None: ...
    def add_label(self, number: int, label: str) -> None: ...
    def remove_label(self, number: int, label: str) -> None: ...
    def sleep(self, seconds: float) -> None: ...


# ── pure logic ──────────────────────────────────────────────────────────────────


def parallel_if_full_suite(cmd: Sequence[str], *, xdist: bool) -> tuple[str, ...]:
    """The full-suite pytest command with ``-n auto`` added when xdist is installed (#581).

    Targeted runs (pytest plus file paths) and every other command pass through unchanged.
    """
    if xdist and tuple(cmd) == PYTEST_CHECK:
        return (*cmd, *XDIST_ARGS)
    return tuple(cmd)


def pytest_env(env: Mapping[str, str], root: Path) -> dict[str, str]:
    """``env`` with ``--basetemp=<root>/.pytest-tmp`` added to PYTEST_ADDOPTS when it has none."""
    out = dict(env)
    opts = out.get("PYTEST_ADDOPTS", "")
    if "--basetemp" not in opts:
        out["PYTEST_ADDOPTS"] = f"{opts} --basetemp={shlex.quote(str(root / BASETEMP_DIR))}".strip()
    return out


def resolve_append_conflicts(text: str) -> str | None:
    """Resolve diff3 conflict blocks that are pure insertions of list bullets.

    A block qualifies only when its base section is present and empty (neither side deleted
    or edited anything; both inserted at the same spot) and both sides hold only bullets.
    Returns the resolved text, ``main``'s lines (theirs) before the branch's (ours) in each
    block, or ``None`` when any block fails the test. Markers without a base section (the
    default conflict style) never qualify, since a deletion could hide in them.
    """
    if "<<<<<<<" not in text:
        return text
    ok = True

    def _sub(m: re.Match[str]) -> str:
        nonlocal ok
        base = m.group("base")
        ours = [ln for ln in m.group("ours").splitlines() if ln.strip()]
        theirs = [ln for ln in m.group("theirs").splitlines() if ln.strip()]
        if base is None or base.strip():
            ok = False
            return m.group(0)
        if not all(BULLET_RE.match(ln) for ln in [*ours, *theirs]):
            ok = False
            return m.group(0)
        merged = theirs + [ln for ln in ours if ln not in theirs]
        return "\n".join(merged) + "\n"

    out = CONFLICT_RE.sub(_sub, text)
    if not ok or "<<<<<<<" in out or ">>>>>>>" in out:
        return None
    return out


def unchecked_boxes(body: str) -> list[str]:
    """Template checklist items still ``- [ ]`` in the PR body."""
    return [m.group(1).strip() for m in UNCHECKED_RE.finditer(body)]


def closed_issues(body: str) -> set[int]:
    return {int(n) for n in CLOSES_RE.findall(body)}


def issue_of_branch(branch: str) -> int | None:
    m = BRANCH_ISSUE_RE.match(branch)
    return int(m.group(1)) if m else None


def required_reviews(paths: Sequence[str]) -> set[str]:
    """Specialist reviews the touched paths require, per agents.md.

    A C-quoted path (``pr_data``, ``review_covers_head``) is unquoted first, so a quoted
    ``src/tradepartner/picks/...`` still gates its reviewers (#3885).
    """
    out: set[str] = set()
    for p in paths:
        p = _c_unquote(p)
        if p.startswith(QUANT_PREFIXES):
            out.add(QUANT_AUDITOR)
        if p.startswith(SAFETY_PREFIXES):
            out.add(SAFETY_REVIEWER)
    return out


def missing_reviews(required: set[str], comments: Sequence[str]) -> list[str]:
    """Required reviews whose latest verdict comment is not PASS.

    A verdict is the **first line** of a PR comment, ``<agent>: PASS``, ``PASS WITH FIXES``
    or ``FAIL``; comments are read in order and the latest verdict per agent wins. Only
    ``PASS`` passes: ``PASS WITH FIXES`` leaves SHOULD FIX findings open, so it counts once
    the re-review after the fixes posts a later ``PASS`` (#356). The whole rest of the first
    line is the verdict, so ``PASS (with fixes)`` or ``PASS / FAIL`` is not a pass. The PR
    body does not count: the template itself names both agents there. In this solo repo
    every comment comes from the owner's account, so this is a process gate, not an
    authentication boundary.
    """
    latest: dict[str, str] = {}
    for c in comments:
        m = VERDICT_RE.match(c)
        if m:
            latest[m.group("agent").lower()] = " ".join(m.group("verdict").split()).lower()
    return sorted(r for r in required if latest.get(r) != "pass")


def review_shas(comments: Sequence[str]) -> dict[str, str]:
    """Each agent's latest verdict comment's ``reviewed at <sha>``, if that comment has one."""
    reviewed_at: dict[str, str] = {}
    for comment in comments:
        verdict = VERDICT_RE.match(comment)
        if verdict:
            sha = re.match(r"[^\r\n]*\r?\nreviewed at ([0-9a-f]{8,40})(?:\r?\n|\Z)", comment)
            agent = verdict.group("agent").lower()
            if sha:
                reviewed_at[agent] = sha.group(1)
            else:
                reviewed_at.pop(agent, None)
    return reviewed_at


def tick_reviewer_boxes(
    body: str, required: set[str], comments: Sequence[str]
) -> tuple[str, list[str], list[str], list[str], dict[str, str]]:
    """Return the edited body, other boxes, changed lines, missing SHAs, and review SHAs."""
    reviewed_at = review_shas(comments)
    # Only boxes outside fenced code blocks count, and only the template's own reviewer
    # line is ticked, and only when exactly one such line is unticked (#1823).
    lines = body.splitlines(keepends=True)
    boxes: dict[int, str] = {}
    fence: str | None = None
    for i, line in enumerate(lines):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line.rstrip("\r\n"))
        if marker and fence is None:
            candidate, info = marker.groups()
            if candidate[0] == "~" or "`" not in info:
                fence = candidate
        elif (
            marker
            and fence
            and marker.group(1)[0] == fence[0]
            and len(marker.group(1)) >= len(fence)
            and not marker.group(2).strip()
        ):
            fence = None
        elif fence is None and (m := UNCHECKED_RE.match(line.rstrip("\r\n"))):
            boxes[i] = m.group(1).strip()
    if fence is not None:
        raise ReadyError("PR body has an unclosed code fence; close it before checking boxes")
    review = [i for i, label in boxes.items() if label.startswith(REVIEWER_BOX_PREFIX)]
    if len(review) != 1:
        return body, list(boxes.values()), [], [], reviewed_at
    other = [label for i, label in boxes.items() if i != review[0]]
    missing_sha = sorted(required - reviewed_at.keys())
    if missing_sha:
        return body, other, [], missing_sha, reviewed_at
    suffix = (
        "; ".join(f"{agent}: PASS at {reviewed_at[agent][:8]}" for agent in sorted(required))
        if required
        else "n/a, none required"
    )
    original = lines[review[0]]
    text = original.rstrip("\r\n")
    ending = original[len(text) :]
    lines[review[0]] = text.replace("- [ ]", "- [x]", 1) + "; " + suffix + ending
    return "".join(lines), other, [lines[review[0]].rstrip("\r\n")], [], reviewed_at


def _run_id(details_url: str) -> int:
    """The workflow run id in a check's details URL (``.../actions/runs/<id>/job/...``)."""
    m = re.search(r"/actions/runs/(\d+)", details_url)
    return int(m.group(1)) if m else 0


def matrix_base(name: str) -> str:
    """The bare name of a known matrix job's child: ``pytest-shard (3)`` -> ``pytest-shard``.

    GitHub reports a matrix job both as the bare name (when the whole matrix is skipped or
    cancelled before it fans out) and as ``<base> (<index>)`` for each child. Only a known
    matrix job (``MATRIX_JOBS``) is stripped, so a non-matrix job whose name ends in a
    parenthesised token keeps its own name and never pairs with its stem. A name that is
    already bare, or is not a known matrix child, is returned unchanged.
    """
    if name in MATRIX_JOBS:
        return name
    base = MATRIX_SUFFIX_RE.sub("", name)
    return base if base in MATRIX_JOBS else name


def is_cancelled(run: CheckRun) -> bool:
    """A run GitHub concluded ``CANCELLED`` once it finished. A cancelled job is
    ``COMPLETED`` (an in-progress run has no conclusion yet)."""
    return run.conclusion.upper() == "CANCELLED" and run.status.upper() == "COMPLETED"


def is_later_than(run: CheckRun, other: CheckRun) -> bool:
    """Whether ``run`` belongs to a later workflow run than ``other``: by run id when both
    are known, else by start time. A rerun can share a workflow id, so its later start
    time breaks that tie. Unknown ordering is never "later"."""
    if run.run_id and other.run_id and run.run_id != other.run_id:
        return run.run_id > other.run_id
    if run.started_at and other.started_at:
        return run.started_at > other.started_at
    return False


def latest_named_runs(runs: Sequence[CheckRun]) -> tuple[CheckRun, ...]:
    """Keep each check name's latest known run; retain ambiguous peers to fail closed."""
    return tuple(
        run
        for run in runs
        if not any(other.name == run.name and is_later_than(other, run) for other in runs)
    )


def checks_state(checks: HeadChecks, sha: str) -> str:
    """``pending`` | ``success`` | ``failure`` | ``cancelled`` for the CI on one commit.

    ``pending`` also covers "GitHub has not seen this commit yet", "no runs reported
    yet", and "the required ``checks`` run hasn't appeared in the rollup yet": none of
    those is green (git-workflow: CI must have run on the exact commit). The last case
    matters since #1112: ``checks`` now ``needs:`` other jobs, so GitHub does not create
    its check run until those finish, and a rollup can otherwise show every run so far
    (e.g. ``checks-fast``, ``claims``) green while the run that actually gates pytest
    hasn't started.

    Since #1192 a draft's run (no ``ci:run`` label) never reports ``checks``: its
    aggregator is ``checks (draft, no shards)``, which gates nothing and is ignored here,
    so a draft's head stays pending until a full run reports ``checks``. That full run
    (``ready_pr`` labels the draft) can cancel a draft run still going on the same head; a
    ``CANCELLED`` run is ignored when a non-cancelled run of the same exact name is on the
    head. A non-cancelled matrix child also excuses its cancelled bare parent -- the full
    run's ``pytest-shard (N)`` excuses a cancelled ``pytest-shard`` cancelled before it
    fanned out -- but never a cancelled sibling child: a cancelled ``pytest-shard (3)``
    needs its own ``pytest-shard (3)`` success (#1254). A ``CANCELLED`` check is also
    ignored when a later workflow run (by run id, else start time) on the head has a
    ``SUCCESS`` check, whatever the names (#1844). A lone ``CANCELLED`` ``checks``
    with every run on the head completed is ``cancelled`` (#1201): the caller may
    re-trigger once, and it is never green. A failed ``checks`` aggregator whose own
    ``checks-fast`` was cancelled is superseded by a newer run with ``checks-fast``
    on the same head (#1856). Any other lone ``CANCELLED`` still fails.
    """
    if checks.sha != sha or not checks.runs:
        return "pending"
    live = [
        (run, matrix_base(run.name), is_cancelled(run))
        for run in latest_named_runs(checks.runs)
        if run.name != DRAFT_CHECKS
    ]
    # The exact names and bare matrix names a finished, non-cancelled run excuses.
    finished: set[str] = set()
    for run, base, cancelled in live:
        if not cancelled:
            finished.add(run.name)
            finished.add(base)

    # A cancelled check is also excused by a SUCCESS in a later workflow run on this head,
    # whatever the names (the draft run's cancelled `pytest-shard` vs the full run's
    # `pytest-shard (N)`, #1844). Cross-name excusal requires a DIFFERENT, LATER run_id;
    # same run_id with later start time does not count (the cancelled check never passed).
    def _cross_run_later(ok: CheckRun, cancelled: CheckRun) -> bool:
        return ok.run_id != 0 and cancelled.run_id != 0 and ok.run_id > cancelled.run_id

    succeeded = [
        run
        for run, _base, cancelled in live
        if not cancelled
        and run.status.upper() == "COMPLETED"
        and run.conclusion.upper() == "SUCCESS"
    ]

    def superseded_failed_aggregator(run: CheckRun) -> bool:
        # A cancelled workflow may emit FAILURE for its `checks` aggregator rather than
        # CANCELLED (#1856). Its cancelled checks-fast plus a newer run on the same head
        # mean this failure is stale even before the newer `checks` job appears.
        return (
            run.name == "checks"
            and run.conclusion.upper() == "FAILURE"
            and run.run_id != 0
            and any(
                old.name == "checks-fast" and is_cancelled(old) and old.run_id == run.run_id
                for old in checks.runs
            )
            and any(
                newer.name == "checks-fast" and is_later_than(newer, run) for newer in checks.runs
            )
        )

    runs = [
        run
        for run, _base, cancelled in live
        if not superseded_failed_aggregator(run)
        and not (
            cancelled
            and (
                run.name in finished
                # never a cancelled `checks`: only a later `checks` excuses it (#1201)
                or (run.name != "checks" and any(_cross_run_later(ok, run) for ok in succeeded))
            )
        )
    ]
    if not any(r.name == "checks" for r in runs):
        return "pending"
    if any(r.status.upper() != "COMPLETED" for r in runs):
        return "pending"
    if all(r.conclusion.upper() in {"SUCCESS", "NEUTRAL", "SKIPPED"} for r in runs):
        return "success"
    ok = {"SUCCESS", "NEUTRAL", "SKIPPED", "CANCELLED"}
    if all(r.conclusion.upper() == "CANCELLED" for r in runs if r.name == "checks") and all(
        r.conclusion.upper() in ok for r in runs
    ):
        return "cancelled"
    return "failure"


def list_bullets(text: str, heading: str) -> list[str]:
    """Bullets under ``heading`` (a ``## `` section) up to the next ``## `` heading."""
    out: list[str] = []
    inside = False
    for ln in text.splitlines():
        if ln.startswith("## "):
            inside = ln.strip() == heading
            continue
        if inside and BULLET_RE.match(ln):
            out.append(ln.rstrip())
    return out


def added_list_bullets(main_text: str, branch_text: str, heading: str) -> list[str]:
    """Bullets the branch adds under ``heading`` that ``main`` does not have."""
    have = set(list_bullets(main_text, heading))
    return [b for b in list_bullets(branch_text, heading) if b not in have]


def is_fold(diff_names: Sequence[str], deleted: Sequence[str]) -> bool:
    """A fold deletes fragment files while touching the shared files."""
    return any(p.startswith(FRAGMENT_DIRS) for p in deleted) and any(
        p in SHARED_FILES for p in diff_names
    )


def missing_fragments(branch: str, diff_names: Sequence[str]) -> list[str]:
    """The fragment file the branch's issue needs but the diff does not add: one
    ``changelog.d/<issue>-<slug>.md`` (#351), or the pre-#351 ``docs/status.d/`` one."""
    issue = issue_of_branch(branch)
    if issue is None:
        return []
    have = tuple(f"{d}{issue}-" for d in FRAGMENT_DIRS)
    if any(d.startswith(have) for d in diff_names):
        return []
    return [f"changelog.d/{issue}-<slug>.md"]


def own_changelog_fragments(
    branch: str, diff_names: Sequence[str], deleted: Collection[str]
) -> list[str]:
    """The ``changelog.d/<issue>-*`` fragments of the branch's issue that the diff adds or
    edits (not deletes): the texts ``lacks_changelog_bullets`` reads. Shared with
    ``merge_train`` (#764) so both read the same files."""
    issue = issue_of_branch(branch)
    if issue is None:
        return []
    return [p for p in diff_names if p.startswith(f"changelog.d/{issue}-") and p not in deleted]


def plan_ticks(main_text: str, branch_text: str) -> list[str]:
    """Task ids whose plan box is open on ``main`` and ticked on the branch (#2280)."""
    open_on_main = {
        m.group("id")
        for ln in main_text.splitlines()
        if (m := PLAN_BOX_RE.match(ln)) and m.group("done") == " "
    }
    return [
        m.group("id")
        for ln in branch_text.splitlines()
        if (m := PLAN_BOX_RE.match(ln)) and m.group("done") == "x" and m.group("id") in open_on_main
    ]


def fragment_tasks(fragment_texts: Sequence[str]) -> dict[str, int]:
    """``{task id: PR number}`` from the fragments' ``task: Tn (PR #n)`` lines (#2280)."""
    return {
        m.group("id"): int(m.group("pr"))
        for text in fragment_texts
        for ln in text.splitlines()
        if (m := FRAGMENT_TASK_RE.match(ln.strip()))
    }


def stray_task_lines(
    issue: int | None, number: int, tasks: Sequence[str], fragment_texts: Mapping[str, str]
) -> list[str]:
    """``task:`` lines in ``fragment_texts`` (path -> text) that are not this PR's to add
    (#2280): outside ``changelog.d/<issue>-*``, naming another PR, or naming a task the
    issue does not carry as a ``task:`` label."""
    bad: list[str] = []
    for path, text in sorted(fragment_texts.items()):
        own = issue is not None and path.startswith(f"changelog.d/{issue}-")
        for ln in text.splitlines():
            if not (m := FRAGMENT_TASK_RE.match(ln.strip())):
                continue
            if not own or int(m.group("pr")) != number or m.group("id") not in tasks:
                bad.append(f"{path}: {ln.strip()}")
    return bad


def lacks_changelog_bullets(branch: str, fragment_texts: Sequence[str]) -> bool:
    """On a ``feat/`` or ``fix/`` branch, whether none of the issue's added
    ``changelog.d`` fragments holds a CHANGELOG heading with a bullet (a STATUS-only
    fragment, or only an old ``docs/status.d`` one, does not record the change)."""
    if not branch.startswith(("feat/", "fix/")):
        return False
    for text in fragment_texts:
        heading = False
        for line in text.splitlines():
            if line.startswith("### "):
                heading = True
            elif heading and BULLET_RE.match(line):
                return False
    return True


def exam_ledger_refusal(main_text: str | None, branch_text: str | None) -> str | None:
    """Why a PR's copy of the exam ledger (`branch_text`, None when the PR deletes it)
    may not replace `origin/main`'s (`main_text`, None when main has none), or None.

    T381b's `check_append_only` is the rule; a new ledger is checked as appended to an
    empty one with its own `budget` and `budget_adr` (#3147)."""
    from tradepartner.execution import exam_ledger

    if branch_text is None:
        return f"this PR deletes {EXAM_LEDGER}; the ledger is append-only"
    try:
        if main_text is None:
            ledger = exam_ledger.load_ledger(branch_text)
            main_text = f"budget = {ledger.budget}\nbudget_adr = {json.dumps(ledger.budget_adr)}\n"
        exam_ledger.check_append_only(main_text, branch_text)
    except exam_ledger.ExamLedgerRefused as exc:
        return str(exc)
    return None


def exam_ledger_budget_change(main_text: str | None, branch_text: str) -> str | None:
    """The `budget` / `budget_adr` change a PR's ledger copy makes, worded for the
    owner, or None. `check_append_only` lets `budget` move with any new `budget_adr`,
    so only the class-B rule (the owner's word) guards that pair (#3147)."""
    from tradepartner.execution import exam_ledger

    if main_text is None:
        return None
    old, new = exam_ledger.load_ledger(main_text), exam_ledger.load_ledger(branch_text)
    parts = []
    if old.budget != new.budget:
        parts.append(f"budget {old.budget} -> {new.budget}")
    if old.budget_adr != new.budget_adr:
        parts.append(f"budget_adr {old.budget_adr!r} -> {new.budget_adr!r}")
    return "; ".join(parts) or None


def tests_needed(paths: Sequence[str]) -> bool:
    """Whether the diff can make pytest fail: it touches code, tests, CI, deps or config."""
    return any(p.startswith(TEST_TRIGGER_PREFIXES) or p in TEST_TRIGGER_FILES for p in paths)


def _module_tests(path: str, test_sources: Mapping[str, str]) -> set[str]:
    """Test files that import the module at ``src/<dotted>.py``, by name."""
    dotted = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
    parent, _, stem = dotted.rpartition(".")
    direct = re.compile(rf"\b{re.escape(dotted)}\b")
    from_parent = re.compile(
        rf"\bfrom\s+{re.escape(parent)}\s+import\s+(?:\([^)]*|[^\n]*)\b{re.escape(stem)}\b"
    )
    return {
        test
        for test, text in test_sources.items()
        if direct.search(text) or from_parent.search(text)
    }


def is_core_path(path: str) -> bool:
    """Whether ``path`` is on ``CORE_PATHS``, a dependency file or a conftest: full suite."""
    return (
        path in FULL_SUITE_FILES
        or path.rpartition("/")[2] == "conftest.py"
        or path.startswith(CORE_PATHS)
    )


def _tests_reaching(
    path: str, src_sources: Mapping[str, str], test_sources: Mapping[str, str]
) -> set[str]:
    """Tests that import ``src/`` module ``path``, or a ``src/`` module that imports it, etc."""
    seen = {path}
    queue = [path]
    found: set[str] = set()
    while queue:
        current = queue.pop()
        found |= _module_tests(current, test_sources)
        for importer in _module_tests(current, src_sources) - seen:
            seen.add(importer)
            queue.append(importer)
    return found


def targeted_tests(
    paths: Sequence[str],
    test_sources: Mapping[str, str],
    deleted: Collection[str] = (),
    src_sources: Mapping[str, str] | None = None,
) -> tuple[str, ...] | None:
    """The test files a diff maps to, or ``None`` for the full suite (#456, #3795).

    ``test_sources`` maps every tracked ``tests/**/test_*.py`` path to its text. A changed
    test file runs itself; a ``src/`` module runs every test file that imports it by name,
    or imports a ``src/`` module that imports it (when ``src_sources`` maps the tracked
    ``src/**.py`` files to their text), plus the static checks over its subtree
    (``TREE_SCAN_TESTS``); a file under ``scripts/`` runs the tests that name it. Anything
    whose effect cannot be told falls back to the full suite: a core path (``is_core_path``:
    config, store, execution, broker adapters, ``.github/workflows/``, fixtures, a ``conftest.py``,
    dependency files), a non-test file under ``tests/``, a package ``__init__``, a non-Python
    file under ``src/``, a deleted module, and a module or script no test names. Docs map to
    nothing. A test file not in ``test_sources`` (deleted or renamed away) is not run.
    ``tests/test_docs_budget.py`` is left out: it always runs on its own. Pass ``deleted``
    from a ``--no-renames`` diff, so a moved module counts as gone.
    """
    selected: set[str] = set()
    for p in paths:
        name = p.rpartition("/")[2]
        if is_core_path(p):
            return None
        if p.startswith("tests/"):
            if not (name.startswith("test_") and name.endswith(".py")):
                return None
            selected.add(p)
        elif p.startswith("src/"):
            if p in deleted or not p.endswith(".py") or name == "__init__.py":
                return None
            found = _tests_reaching(p, src_sources or {}, test_sources)
            if not found:
                return None
            selected |= found
            for prefix, scans in TREE_SCAN_TESTS.items():
                if p.startswith(prefix):
                    selected.update(scans)
        elif p.startswith(("scripts/", ".github/")):
            mention = re.compile(rf"\b{re.escape(name)}\b")
            found = {t for t, text in test_sources.items() if mention.search(text)}
            if not found and p.startswith("scripts/"):
                return None
            selected |= found
    selected &= set(test_sources)
    selected.discard(DOCS_BUDGET_TEST)
    return tuple(sorted(selected))


def ci_scope(
    paths: Sequence[str],
    test_sources: Mapping[str, str],
    deleted: Collection[str] = (),
    src_sources: Mapping[str, str] | None = None,
) -> tuple[str, tuple[str, ...]]:
    """What CI runs on a PR (#3795): ``("none", ())``, ``("full", ())`` or ``("files", args)``.

    ``none`` when the diff cannot fail pytest (``tests_needed``); ``full`` when
    ``targeted_tests`` cannot tell (a core path, an unmapped file); otherwise the mapped test
    files plus the whole-tree static checks (``STATIC_INVARIANT_TESTS``) and the docs budget,
    which any diff can break; ``full`` too when more than ``MAX_TARGETED_FILES`` files map.
    CI's ``scope`` job prints this (``--ci-scope``).
    """
    if not tests_needed(paths):
        return "none", ()
    selected = targeted_tests(paths, test_sources, deleted, src_sources)
    if selected is None:
        return "full", ()
    if len(selected) > MAX_TARGETED_FILES:
        return "full", ()
    return "files", tuple(sorted({*selected, *STATIC_INVARIANT_TESTS, DOCS_BUDGET_TEST}))


def targeted_shards(files: Sequence[str]) -> int:
    """CI shards for a targeted run: ``TARGET_FILES_PER_SHARD`` mapped files each.

    The always-run checks (``STATIC_INVARIANT_TESTS``, the docs budget) are a fixed ~30 s and
    do not count.
    """
    always = {*STATIC_INVARIANT_TESTS, DOCS_BUDGET_TEST}
    count = len({f.partition("::")[0] for f in files if f not in always})
    return max(1, min(CI_SHARDS, -(-count // TARGET_FILES_PER_SHARD)))


# ── the flow ────────────────────────────────────────────────────────────────────


def ready(
    r: Runner,
    number: int,
    *,
    dry_run: bool = False,
    allow_shared_files: bool = False,
    run_tests: bool | None = None,
    full_tests: bool = False,
    wait: bool = True,
    timeout_s: int = CI_TIMEOUT_S,
    poll_s: int = CI_POLL_S,
    retrigger_grace_s: int = RETRIGGER_GRACE_S,
) -> int:
    pr = r.pr(number)

    def say(msg: str) -> None:
        print(msg, flush=True)

    # 1. right branch, clean tree
    branch = r.git("rev-parse", "--abbrev-ref", "HEAD")
    if branch != pr.branch:
        raise ReadyError(f"PR #{number} is on '{pr.branch}' but this checkout is on '{branch}'")
    if pr.branch in {pr.base, "main", "HEAD"}:
        raise ReadyError(
            f"refusing to work on branch '{pr.branch}'; PRs come from feature branches"
        )
    if r.git("status", "--porcelain"):
        raise ReadyError("working tree is not clean; commit or stash first")
    say(f"PR #{number}: branch {branch}, base {pr.base}")

    # 2. up to date with main
    r.git("fetch", "-q", "origin")
    main_ref = f"origin/{pr.base}"
    if r.git_ok("merge-base", "--is-ancestor", main_ref, "HEAD"):
        say(f"already contains {main_ref}")
    else:
        _merge_main(r, main_ref, say)

    # 3. fragments and shared lists
    # --no-renames: a file moved out of src/ must list its old path too.
    touched = [
        path
        for path in r.git("diff", "--no-renames", "--name-only", "-z", f"{main_ref}...HEAD").split(
            "\0"
        )
        if path
    ]
    deleted = r.git("diff", "--name-only", "--diff-filter=D", f"{main_ref}...HEAD").splitlines()
    if not allow_shared_files:
        added: list[str] = []
        for path, heading in ((SHARED_FILES[0], STATUS_LIST), (SHARED_FILES[1], CHANGELOG_LIST)):
            if path in touched:
                main_text = (
                    r.git("show", f"{main_ref}:{path}")
                    if r.git_ok("cat-file", "-e", f"{main_ref}:{path}")
                    else ""
                )
                added += [
                    f"{path}: {b}" for b in added_list_bullets(main_text, r.read(path), heading)
                ]
        if added and not is_fold(touched, deleted):
            raise ReadyError(
                "this PR adds lines to the shared lists:\n  "
                + "\n  ".join(added)
                + "\nMove them into fragments (`uv run python scripts/fragments.py add <issue> "
                "--slug <slug> --status ... --added ...`) and remove only those lines from the "
                "shared files (teams.md, Shared files). A fold or a process PR may pass "
                "--allow-shared-files."
            )
        missing_frag = missing_fragments(pr.branch, touched)
        if missing_frag:
            raise ReadyError(
                "no fragment for this PR's issue: add "
                + " and ".join(missing_frag)
                + " with `uv run python scripts/fragments.py add <issue> --slug <slug> ...`"
            )
        issue = issue_of_branch(pr.branch)
        own = own_changelog_fragments(pr.branch, touched, deleted)
        if lacks_changelog_bullets(pr.branch, [r.read(p) for p in own]):
            raise ReadyError(
                "a feat/fix PR records its change in CHANGELOG: add a bullet to "
                f"changelog.d/{issue}-<slug>.md (`fragments.py add ... --added/--fixed ...`)"
            )
        # #2280: a build PR names its task in its fragment; the fold ticks the plan line.
        ticked = [
            f"{tid} ({path})"
            for path in touched
            if path.startswith(PLANS_PREFIX) and path.endswith(".md") and path not in deleted
            if r.git_ok("cat-file", "-e", f"{main_ref}:{path}")
            for tid in plan_ticks(r.git("show", f"{main_ref}:{path}"), r.read(path))
        ]
        if ticked and not is_fold(touched, deleted):
            first = ticked[0].split(" ", 1)[0]
            raise ReadyError(
                "this PR ticks plan lines: "
                + ", ".join(ticked)
                + ". Undo the tick and name the task in the fragment instead: "
                f"`fragments.py add {issue} --slug <slug> --task {first} --pr {number} ...` "
                "(or the line `task: Tn (PR #n)` first in it); the fold ticks and collapses "
                "the plan line after merge (#2280)"
            )
    # #3147: the exam ledger is append-only (T381b's check) and class B; outside the
    # --allow-shared-files block, so no flag skips it.
    if EXAM_LEDGER in touched:
        ledger_main = (
            r.git("show", f"{main_ref}:{EXAM_LEDGER}")
            if r.git_ok("cat-file", "-e", f"{main_ref}:{EXAM_LEDGER}")
            else None
        )
        # --no-renames: a renamed ledger is a deletion at its old path, as in `touched`.
        gone = r.git(
            "diff", "--no-renames", "--name-only", "--diff-filter=D", f"{main_ref}...HEAD"
        ).splitlines()
        ledger_branch = None if EXAM_LEDGER in gone else r.read(EXAM_LEDGER)
        if refusal := exam_ledger_refusal(ledger_main, ledger_branch):
            raise ReadyError(f"{EXAM_LEDGER}: {refusal} (ADR 0016 rule 3, #3147)")
        assert ledger_branch is not None  # a deletion is refused above
        budget = exam_ledger_budget_change(ledger_main, ledger_branch)
        say(
            f"{EXAM_LEDGER}: append-only check passed; class B, the owner's word lands it"
            + (f" (changes {budget})" if budget else "")
        )
    # #2280: every `task:` line the diff adds names this PR, sits in this issue's fragment
    # and is one of the issue's `task:` labels; a labelled issue's fragment has its line.
    # Outside the --allow-shared-files block: a merged task line marks a task done for claims.
    issue = issue_of_branch(pr.branch)
    labels = r.issue_labels(issue) if issue is not None else ()
    tasks = [
        lb.removeprefix(TASK_LABEL_PREFIX) for lb in labels if lb.startswith(TASK_LABEL_PREFIX)
    ]
    frag_texts = {
        p: r.read(p)
        for p in touched
        if p.startswith("changelog.d/") and p.endswith(".md") and p not in deleted
        if p != "changelog.d/README.md"
    }
    if stray := stray_task_lines(issue, number, tasks, frag_texts):
        raise ReadyError(
            "task lines this PR may not add: "
            + "; ".join(stray)
            + ". A `task: Tn (PR #n)` line goes only in this issue's fragment, names this PR, "
            "and names a task the issue carries as a `task:Tn` label (#2280)"
        )
    if issue is not None:
        own_texts = [t for p, t in frag_texts.items() if p.startswith(f"changelog.d/{issue}-")]
        named = fragment_tasks(own_texts)
        want = [f"`task: {t} (PR #{number})`" for t in tasks if named.get(t) != number]
        if want:
            raise ReadyError(
                f"issue #{issue} is a plan task: put "
                + " and ".join(want)
                + f" first in changelog.d/{issue}-<slug>.md (`fragments.py add ... --task "
                "Tn --pr n`); the PR never ticks docs/plans, the fold does (#2280)"
            )

    # 4. local checks; pytest only when the diff can fail it (None = decide from the paths),
    # and then only the tests it maps to unless --full-tests (CI runs the full suite)
    checks = [*LOCAL_CHECKS, STATIC_INVARIANT_CHECK]
    if full_tests:
        say("local pytest: the full suite (--full-tests)")
        checks.append(PYTEST_CHECK)
    elif run_tests is False:
        say("skipping local pytest (--no-tests); CI still runs it if the diff touches code")
    elif run_tests is None and tests_needed(touched):
        # CI runs this diff's tests (sharded when it runs the full suite, #1113); a local run
        # of the mapped tests took 40+ min for a config.py diff on the owner's Mac (#1130)
        say("skipping local pytest: CI runs this diff's tests (--tests forces it)")
    elif run_tests:
        sources = {
            p: r.read(p)
            for p in r.git("ls-files", "tests").splitlines()
            if p.rpartition("/")[2].startswith("test_") and p.endswith(".py")
        }
        # --no-renames: a module moved within src/ must count as deleted at its old path
        gone = r.git(
            "diff", "--no-renames", "--name-only", "--diff-filter=D", f"{main_ref}...HEAD"
        ).splitlines()
        src_sources = {
            p: r.read(p) for p in r.git("ls-files", "src").splitlines() if p.endswith(".py")
        }
        selected = targeted_tests(touched, sources, gone, src_sources)
        if selected is None or (run_tests and not selected):
            say("local pytest: the full suite (the diff's tests cannot be told from its paths)")
            checks.append(PYTEST_CHECK)
        elif selected:
            say(f"local pytest: {len(selected)} targeted file(s), as CI selects them")
            checks.append((*PYTEST_CHECK, *selected))
        else:
            say("skipping local pytest: no test maps to the diff")
    else:
        say("skipping local pytest: no code, test, script, dependency or CI changes")
    for cmd in checks:
        say(f"$ {' '.join(cmd)}")
        if not r.run_check(cmd):
            if cmd == STATIC_INVARIANT_CHECK:
                raise ReadyError(
                    "static invariant tests failed (whole-tree boundary/literal/import "
                    "checks CI would fail on); fix them before the push: "
                    + " ".join(STATIC_INVARIANT_TESTS)
                )
            raise ReadyError(f"local check failed: {' '.join(cmd)}")

    # 5. template, linked issue, specialist reviews
    required = required_reviews(touched)
    new_body, other_boxes, ticked, missing_sha, reviewed_at = tick_reviewer_boxes(
        pr.body, required, pr.comments
    )
    if other_boxes:
        raise ReadyError(
            "PR body still has unticked boxes (tick them or write n/a and why): "
            + "; ".join(other_boxes)
        )
    issue = issue_of_branch(pr.branch)
    if issue is not None and issue not in closed_issues(pr.body):
        raise ReadyError(f"PR body must say `Closes #{issue}` (the branch's issue)")
    missing = missing_reviews(required, pr.comments)
    if missing:
        raise ReadyError(
            "run these reviews, address findings and re-run them until the latest PR comment "
            "verdict line is `<agent>: PASS` (PASS WITH FIXES needs a re-review) for each: "
            + ", ".join(missing)
        )
    if missing_sha:
        raise ReadyError(
            "latest PASS review comment needs `reviewed at <sha>` before ticking the "
            "reviewer box: " + ", ".join(missing_sha)
        )
    # Every run, not only the one that ticks the box: commits pushed after a ticked PASS
    # still need a review of the new code (#3318).
    if stale := review_covers_head(r, main_ref, required, reviewed_at, touched):
        raise ReadyError(
            f"{', '.join(stale)} review no longer covers the current head; rerun it "
            "before marking ready"
        )
    for line in ticked:
        say(f"reviewer box: {line}")
    if ticked and not dry_run:
        if r.pr(number).body != pr.body:
            raise ReadyError("PR body changed during checks; rerun to avoid overwriting that edit")
        r.edit_body(number, new_body)
    say(f"reviews required: {sorted(required) or 'none'}; all recorded")

    if dry_run:
        say("dry run: stopping before push")
        return 0

    # 6. push, wait for CI on this commit, mark ready
    sha = r.git("rev-parse", "HEAD")
    r.git("push", "origin", f"HEAD:{pr.branch}")
    say(f"pushed {sha[:7]}")
    if pr.draft and RUN_CI_LABEL not in pr.labels and FULL_CI_LABEL not in pr.labels:
        # A draft's run skips the shards and never reports `checks` (#1192). Labelled only
        # once GitHub shows the pushed head on the PR, the label's run is on this head and
        # comes after the push's draft run (which it cancels; `checks_state` reads that as
        # superseded). Labelling before the push could let the label's run on the old head
        # start last and cancel the full run on this one (code review on #1196).
        if not _wait_for_head(r, number, sha, timeout_s, poll_s):
            raise ReadyError(f"PR #{number} head is not {sha[:7]} on GitHub yet; run again")
        r.add_label(number, RUN_CI_LABEL)
        say(f"draft PR: added {RUN_CI_LABEL} so CI runs this diff's tests on {sha[:7]}")
    if not wait:
        say("not waiting for CI (--no-wait); PR left as is")
        return 0
    state = _wait_for_ci(r, number, sha, timeout_s, poll_s, say, retrigger_grace_s)
    if state != "success":
        raise ReadyError(f"CI {state} on {sha[:7]}; fix and run again")
    if pr.draft:
        r.mark_ready(number)
        say(f"PR #{number} marked ready for review")
    else:
        say(f"PR #{number} was already ready; CI green on {sha[:7]}")
    return 0


HUNK_RE = re.compile(r"^@@ -\S+ \+\S+ @@")


def _own_patch(r: Runner, main_ref: str, ref: str, path: str) -> list[str]:
    """The PR's own change to ``path`` at ``ref``: the diff from the merge base with main,
    with ``index`` lines dropped and hunk line numbers blanked (the function-name part of
    a hunk header stays), so a main merge that only shifts line numbers compares equal
    while a hunk moved to other context does not."""
    out = r.git("diff", "--no-renames", f"{main_ref}...{ref}", "--", path)
    return [HUNK_RE.sub("@@ @@", ln) for ln in out.splitlines() if not ln.startswith("index ")]


def own_changes_since(
    r: Runner, main_ref: str, sha: str, touched: Sequence[str], head: str = "HEAD"
) -> list[str]:
    """PR-owned paths whose own change differs between the reviewed ``sha`` and ``HEAD``.

    A path counts only if it changed in ``sha..HEAD`` and is in the PR's diff against
    main; then equal blobs mean unchanged, a binary file that differs counts, and a text
    file counts when its own patch against main differs at the two commits. So a main
    merge, even one touching a file the PR also edits, does not stale a review (#1851).
    Paths no reviewer gates (docs/plans, changelog.d) are dropped by ``required_reviews``.
    A ``touched`` path may be C-quoted as in ``--name-only`` output (a ``"``, ``\\``, tab,
    newline or non-ASCII byte in the name; merge_train's ``pr_data`` reads them so, and
    so does ``review_covers_head``) while the raw ``-z`` diff lists it unquoted, so it is
    unquoted here first; a quoted name that cannot be decoded counts as changed, to
    fail closed (#3885). The result keeps each path as ``touched`` spells it, which is
    what callers match it by (``required_reviews``, ``path in changed``).
    """
    out: list[str] = []
    changed = r.git("diff", "--no-renames", "--name-only", "-z", f"{sha}..{head}").split("\0")
    for path in dict.fromkeys(touched):
        raw = _c_unquote(path)
        if raw not in changed:
            if raw == path and path.startswith('"'):
                out.append(path)  # a quoted name that could not be decoded: fail closed
            continue
        if r.git("ls-tree", sha, "--", raw) == r.git("ls-tree", head, "--", raw):
            continue
        if r.git("diff", "--numstat", sha, head, "--", raw).startswith("-\t-"):
            out.append(path)  # binary: no line patch to compare
        elif _own_patch(r, main_ref, sha, raw) != _own_patch(r, main_ref, head, raw):
            out.append(path)
    return out


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _is_octal_escape(src: str, i: int) -> bool:
    """Whether ``src[i]`` starts a git ``\\ooo`` escape: three octal digits, value <= 255.

    git writes every non-printable byte that way, so a non-octal digit or a value past
    255 is a malformed name, left to the caller to fail closed on (#3885).
    """
    digits = src[i + 1 : i + 4]
    return len(digits) == 3 and all(d in "01234567" for d in digits) and int(digits, 8) <= 255


def _c_unquote(path: str) -> str:
    """The raw name of a path git C-quotes in ``--name-only`` output, else ``path`` (#3885).

    git wraps a name holding a ``"``, ``\\``, tab, newline or a byte >= 0x80 in ``"`` and
    escapes ``"``, ``\\``, ``\\a\\b\\t\\n\\v\\f\\r`` and every other non-printable byte as
    ``\\ooo`` octal, leaving valid UTF-8 bytes as they are; so only escapes are decoded,
    never the bytes themselves.
    """
    if not path.startswith('"') or not path.endswith('"'):
        return path
    src, out, i = path[1:-1], bytearray(), 0
    while i < len(src):
        ch = src[i]
        if ch != "\\" or i + 1 == len(src):
            out += ch.encode()
            i += 1
        elif src[i + 1] in _C_ESCAPES:
            out.append(_C_ESCAPES[src[i + 1]])
            i += 2
        elif _is_octal_escape(src, i):
            out.append(int(src[i + 1 : i + 4], 8))
            i += 4
        else:
            return path
    return out.decode("utf-8", "surrogateescape")


def review_covers_head(
    r: Runner,
    main_ref: str,
    required: set[str],
    reviewed_at: Mapping[str, str],
    touched: Sequence[str],
    head: str = "HEAD",
) -> list[str]:
    """Required reviewers whose ``reviewed at`` commit no longer covers ``head`` (#3318).

    A review covers the head when its commit is an ancestor of ``head`` and no PR-owned
    path a reviewer gates changed since, so a merge of main that touches none of the PR's
    own files still passes (#1851). A reviewer with no recorded commit, or one the clone
    cannot see, is stale: fail closed.
    """
    stale: list[str] = []
    for agent in sorted(required):
        sha = reviewed_at.get(agent)
        if (
            not sha
            or not r.git_ok("merge-base", "--is-ancestor", sha, head)
            or agent in required_reviews(own_changes_since(r, main_ref, sha, touched, head))
        ):
            stale.append(agent)
    return stale


def _merge_main(r: Runner, main_ref: str, say: Callable[[str], None]) -> None:
    say(f"merging {main_ref}")
    if r.git_ok("-c", "merge.conflictStyle=diff3", "merge", "--no-edit", main_ref):
        return
    conflicted = r.git("diff", "--name-only", "--diff-filter=U").splitlines()
    others = [p for p in conflicted if p not in SHARED_FILES]
    if others:
        r.git("merge", "--abort")
        raise ReadyError(
            f"merge of {main_ref} conflicts in {', '.join(conflicted)}. Only STATUS/CHANGELOG "
            "append conflicts are resolved automatically; resolve these by hand, commit, "
            "and run again."
        )
    for path in conflicted:
        try:
            text = r.read(path)
        except FileNotFoundError:
            text = ""
        if "<<<<<<<" not in text:  # modify/delete or rename: nothing safe to do here
            r.git("merge", "--abort")
            raise ReadyError(
                f"{path}: conflict without markers (deleted or renamed on one side); "
                "resolve by hand, commit, and run again."
            )
        resolved = resolve_append_conflicts(text)
        if resolved is None:
            r.git("merge", "--abort")
            raise ReadyError(
                f"{path}: conflict is not a pure insertion of bullets on both sides (a line "
                "was deleted or edited); resolve by hand, commit, and run again."
            )
        r.write(path, resolved)
        r.git("add", path)
        say(f"resolved append conflict in {path} (kept both sides)")
    r.git("commit", "--no-edit")


def _wait_for_head(r: Runner, number: int, sha: str, timeout_s: int, poll_s: int) -> bool:
    """Wait until GitHub reports ``sha`` as the PR's head; False on timeout."""
    deadline = time.monotonic() + timeout_s
    while r.head_checks(number).sha != sha:
        if time.monotonic() >= deadline:
            return False
        r.sleep(poll_s)
    return True


def _wait_for_ci(
    r: Runner,
    number: int,
    sha: str,
    timeout_s: int,
    poll_s: int,
    say: Callable[[str], None],
    retrigger_grace_s: int = RETRIGGER_GRACE_S,
) -> str:
    """Poll until the head's CI is decided; returns the ``checks_state`` or ``timeout``.

    A ``cancelled`` run (a draft run created after the ``ci:run`` run cancelled it,
    #1201) is re-triggered once by removing and re-adding the label; the old cancelled run
    stays in the rollup for ``retrigger_grace_s`` while the new one starts. Only a
    completed, successful ``checks`` on this exact head ever returns ``success``.
    """
    deadline = time.monotonic() + timeout_s
    say(f"waiting for CI on {sha[:7]} (up to {timeout_s // 60} min)")
    retriggered_at: float | None = None
    while True:
        state = checks_state(r.head_checks(number), sha)
        if state == "cancelled":
            if retriggered_at is None:
                say(f"the CI run on {sha[:7]} was cancelled; re-triggering {RUN_CI_LABEL}")
                r.remove_label(number, RUN_CI_LABEL)
                r.add_label(number, RUN_CI_LABEL)
                retriggered_at = time.monotonic()
                state = "pending"
            elif time.monotonic() - retriggered_at < retrigger_grace_s:
                state = "pending"
        if state != "pending":
            say(f"CI {state}")
            return state
        if time.monotonic() >= deadline:
            return "timeout"
        r.sleep(poll_s)


# ── real runner ─────────────────────────────────────────────────────────────────


def _redact(text: str) -> str:
    """Strip any ``user:token@`` from URLs in tool output before it is shown."""
    return CREDENTIAL_IN_URL_RE.sub("://***@", text.strip())


class ShellRunner:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _git(self, *args: str, check: bool) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.root), *args], check=check, capture_output=True, text=True
        )

    def git(self, *args: str) -> str:
        try:
            return self._git(*args, check=True).stdout.strip()
        except subprocess.CalledProcessError as exc:
            raise ReadyError(f"git {' '.join(args[:2])} failed: {_redact(exc.stderr)}") from None

    def git_ok(self, *args: str) -> bool:
        return self._git(*args, check=False).returncode == 0

    def run_check(self, cmd: Sequence[str]) -> bool:
        cmd = parallel_if_full_suite(cmd, xdist=importlib.util.find_spec("xdist") is not None)
        is_pytest = tuple(cmd[:3]) == ("uv", "run", "pytest")
        env = pytest_env(os.environ, self.root) if is_pytest else None
        return subprocess.run(list(cmd), cwd=self.root, check=False, env=env).returncode == 0

    def read(self, path: str) -> str:
        return (self.root / path).read_text()

    def write(self, path: str, text: str) -> None:
        (self.root / path).write_text(text)

    def _gh(self, *args: str) -> str:
        try:
            return subprocess.run(
                ["gh", *args], cwd=self.root, check=True, capture_output=True, text=True
            ).stdout
        except FileNotFoundError:
            raise ReadyError("gh CLI not found; install it and run `gh auth login`") from None
        except subprocess.CalledProcessError as exc:
            raise ReadyError(f"gh {' '.join(args[:2])} failed: {_redact(exc.stderr)}") from None

    def pr(self, number: int) -> Pr:
        raw = json.loads(
            self._gh(
                "pr",
                "view",
                str(number),
                "--json",
                "number,headRefName,baseRefName,isDraft,body,comments,labels",
            )
        )
        return Pr(
            int(raw["number"]),
            str(raw["headRefName"]),
            str(raw["baseRefName"]),
            bool(raw["isDraft"]),
            str(raw.get("body") or ""),
            tuple(str(c.get("body", "")) for c in raw.get("comments", [])),
            tuple(str(lb.get("name", "")) for lb in raw.get("labels") or []),
        )

    def issue_labels(self, number: int) -> tuple[str, ...]:
        raw = json.loads(self._gh("issue", "view", str(number), "--json", "labels"))
        return tuple(str(lb.get("name", "")) for lb in raw.get("labels") or [])

    def edit_body(self, number: int, body: str) -> None:
        self._gh("pr", "edit", str(number), "--body", body)

    def head_checks(self, number: int) -> HeadChecks:
        raw = json.loads(
            self._gh("pr", "view", str(number), "--json", "headRefOid,statusCheckRollup")
        )
        runs = tuple(
            CheckRun(
                str(c.get("name") or c.get("context") or "?"),
                str(c.get("status") or ("COMPLETED" if c.get("conclusion") else "")),
                str(c.get("conclusion") or c.get("state") or ""),
                _run_id(str(c.get("detailsUrl") or "")),
                str(c.get("startedAt") or ""),
            )
            for c in raw.get("statusCheckRollup") or []
        )
        return HeadChecks(str(raw["headRefOid"]), runs)

    def mark_ready(self, number: int) -> None:
        self._gh("pr", "ready", str(number))

    def add_label(self, number: int, label: str) -> None:
        self._gh("pr", "edit", str(number), "--add-label", label)

    def remove_label(self, number: int, label: str) -> None:
        self._gh("pr", "edit", str(number), "--remove-label", label)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


# ── entry point ─────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ready_pr.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "pr", type=int, nargs="?", help="pull request number (its branch must be checked out)"
    )
    parser.add_argument(
        "--tests-needed",
        action="store_true",
        help="read changed paths from stdin, print yes if pytest must run, else no",
    )
    parser.add_argument(
        "--ci-scope",
        action="store_true",
        help="read changed paths from stdin, print what CI's PR run tests: none, full, or "
        "'files <shards>' followed by one pytest argument per line (#3795)",
    )
    parser.add_argument("--dry-run", action="store_true", help="stop before pushing")
    parser.add_argument(
        "--allow-shared-files",
        action="store_true",
        help="let this PR edit STATUS.md / CHANGELOG.md directly (process PRs only)",
    )
    tests = parser.add_mutually_exclusive_group()
    tests.add_argument(
        "--tests",
        dest="tests",
        action="store_const",
        const=True,
        default=None,
        help="run the mapped tests locally (default: CI runs the full suite instead)",
    )
    tests.add_argument(
        "--no-tests",
        dest="tests",
        action="store_const",
        const=False,
        help="skip local pytest (CI still runs it when the diff touches code)",
    )
    tests.add_argument(
        "--full-tests",
        action="store_true",
        help="run the full pytest suite locally instead of the tests the diff maps to",
    )
    parser.add_argument("--no-wait", action="store_true", help="push but do not wait for CI")
    parser.add_argument("--timeout-min", type=int, default=CI_TIMEOUT_S // 60)
    return parser


def _ci_scope_report(paths: Sequence[str]) -> str:
    """``ci_scope`` for ``paths`` against the checkout in the working directory, as text."""
    root = Path(
        subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], check=True, capture_output=True, text=True
        ).stdout.strip()
    )

    def tracked(prefix: str, test_only: bool) -> dict[str, str]:
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", prefix],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        return {
            p: (root / p).read_text(encoding="utf-8", errors="replace")
            for p in listed
            if p.endswith(".py")
            and (not test_only or p.rpartition("/")[2].startswith("test_"))
            and (root / p).is_file()
        }

    # A moved or removed file is "deleted" for the mapping: it no longer exists in the tree.
    gone = [p for p in paths if not (root / p).is_file()]
    kind, files = ci_scope(paths, tracked("tests", True), gone, tracked("src", False))
    head = f"files {targeted_shards(files)}" if kind == "files" else kind
    return "\n".join([head, *files])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.tests_needed:
        paths = [line.strip() for line in sys.stdin if line.strip()]
        print("yes" if tests_needed(paths) else "no")
        return 0
    if args.ci_scope:
        print(_ci_scope_report([line.strip() for line in sys.stdin if line.strip()]))
        return 0
    if args.pr is None:
        parser.error("the following arguments are required: pr")
    root = Path(
        subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], check=True, capture_output=True, text=True
        ).stdout.strip()
    )
    try:
        return ready(
            ShellRunner(root),
            args.pr,
            dry_run=args.dry_run,
            allow_shared_files=args.allow_shared_files,
            run_tests=args.tests,
            full_tests=args.full_tests,
            wait=not args.no_wait,
            timeout_s=args.timeout_min * 60,
        )
    except ReadyError as exc:
        print(f"NOT READY: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
