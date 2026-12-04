"""Tests for scripts/ready_pr.py: conflict resolution, review routing, CI state and the flow.

Most flow tests use a fake ``Runner``; one staleness test runs real git.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "ready_pr", Path(__file__).resolve().parents[1] / "scripts" / "ready_pr.py"
)
assert _SPEC is not None and _SPEC.loader is not None
ready_pr = importlib.util.module_from_spec(_SPEC)
sys.modules["ready_pr"] = ready_pr
_SPEC.loader.exec_module(ready_pr)

APPEND_CONFLICT = """## Done
- one
<<<<<<< HEAD
- mine (PR #9)
||||||| merged common ancestors
=======
- theirs (PR #8)
>>>>>>> origin/main

## Teams
"""

NO_BASE_CONFLICT = """- one
<<<<<<< HEAD
- mine
=======
- theirs
>>>>>>> origin/main
"""

DELETION_CONFLICT = """- one
<<<<<<< HEAD
- old (PR #1)
- mine
||||||| merged common ancestors
- old (PR #1)
=======
- theirs
>>>>>>> origin/main
"""

REAL_CONFLICT = """- one
<<<<<<< HEAD
- mine
||||||| merged common ancestors
=======
**Updated:** 2026-09-25
>>>>>>> origin/main
"""

TEMPLATE = (Path(__file__).resolve().parents[1] / ".github/pull_request_template.md").read_text()

BODY_OK = """## What & why
x

Closes #69

- [x] `uv run pytest` passes
- [x] Docs updated
"""


TEMPLATE_BOX = "- [ ] The reviewers `scripts/ready_pr.py` requires ran"
TICKED_BOX = TEMPLATE_BOX.replace("- [ ]", "- [x]")


# ── pure logic ──────────────────────────────────────────────────────────────────


def test_append_conflicts_keep_both_sides_main_first() -> None:
    out = ready_pr.resolve_append_conflicts(APPEND_CONFLICT)
    assert out == "## Done\n- one\n- theirs (PR #8)\n- mine (PR #9)\n\n## Teams\n"


def test_append_conflicts_drop_a_line_both_sides_added() -> None:
    text = "<<<<<<< HEAD\n- same\n- mine\n||||||| base\n=======\n- same\n>>>>>>> origin/main\n"
    assert ready_pr.resolve_append_conflicts(text) == "- same\n- mine\n"


def test_conflicts_with_a_deletion_no_base_or_non_bullets_are_not_resolved() -> None:
    assert ready_pr.resolve_append_conflicts(DELETION_CONFLICT) is None  # would resurrect
    assert ready_pr.resolve_append_conflicts(NO_BASE_CONFLICT) is None  # cannot tell
    assert ready_pr.resolve_append_conflicts(REAL_CONFLICT) is None
    assert ready_pr.resolve_append_conflicts("- clean\n") == "- clean\n"


def test_template_boxes_closes_and_branch_issue() -> None:
    body = "- [x] done\n- [ ] Ran it for real\n  - [ ] nested\nCloses #12, fixes #13"
    assert ready_pr.unchecked_boxes(body) == ["Ran it for real", "nested"]
    assert ready_pr.closed_issues(body) == {12, 13}
    assert ready_pr.issue_of_branch("feat/39-as-of") == 39
    assert ready_pr.issue_of_branch("spike/try-duckdb") is None


def test_required_reviews_follow_paths_and_verdicts_come_from_comments_only() -> None:
    req = ready_pr.required_reviews(
        ["src/tradepartner/store/asof.py", "src/tradepartner/adapters/fake_broker.py", "docs/x.md"]
    )
    assert req == {"quant-auditor", "safety-reviewer"}
    assert ready_pr.required_reviews(["docs/plans/x.md", "tests/test_team.py"]) == set()
    assert ready_pr.required_reviews(["src/tradepartner/adapters/edgar.py"]) == req
    # the template names both agents, so the body never satisfies a review
    assert ready_pr.missing_reviews(req, [TEMPLATE, "ran quant-auditor, fine"]) == sorted(req)
    assert ready_pr.missing_reviews(req, ["Quant-Auditor: PASS\ndetails"]) == ["safety-reviewer"]
    assert ready_pr.missing_reviews(req, ["quant-auditor: pass", "safety-reviewer: PASS"]) == []
    # first line only; latest verdict per agent wins; FAIL is recognised
    assert ready_pr.missing_reviews({"quant-auditor"}, ["notes\nquant-auditor: PASS"]) == [
        "quant-auditor"
    ]
    assert ready_pr.missing_reviews(
        {"quant-auditor"}, ["quant-auditor: PASS", "quant-auditor: FAIL\nregression"]
    ) == ["quant-auditor"]
    assert ready_pr.required_reviews([".github/workflows/ci.yml"]) == {"safety-reviewer"}


def test_pass_with_fixes_counts_only_once_a_later_pass_follows() -> None:
    # #356: PASS WITH FIXES means SHOULD FIX findings are open until the re-review says PASS
    qa = {"quant-auditor"}
    assert ready_pr.missing_reviews(qa, ["quant-auditor: PASS WITH FIXES\nfix x"]) == [
        "quant-auditor"
    ]
    assert ready_pr.missing_reviews(
        qa, ["quant-auditor: FAIL", "quant-auditor: PASS WITH FIXES"]
    ) == ["quant-auditor"]
    assert ready_pr.missing_reviews(
        qa, ["quant-auditor: PASS", "quant-auditor: PASS WITH FIXES"]
    ) == ["quant-auditor"]
    assert (
        ready_pr.missing_reviews(
            qa, ["quant-auditor: PASS WITH FIXES", "fixed in abc", "quant-auditor: PASS"]
        )
        == []
    )
    # the whole first line is the verdict: a variant of PASS WITH FIXES is not a PASS
    for line in (
        "PASS  WITH FIXES",
        "PASS (with fixes)",
        "PASS-WITH-FIXES",
        "PASS / FAIL",
        "PASSED",
        "",
    ):
        assert ready_pr.missing_reviews(qa, [f"quant-auditor: {line}"]) == ["quant-auditor"], line
    assert ready_pr.missing_reviews(qa, ["\nquant-auditor: PASS"]) == ["quant-auditor"]
    for ok in ("quant-auditor:PASS", "  Quant-Auditor:   pass  \r\nbody"):
        assert ready_pr.missing_reviews(qa, [ok]) == [], ok


REPO = Path(__file__).resolve().parents[1]
# Listed on purpose before the module exists; drop an entry once its module lands.
PLANNED_PREFIXES = {
    "src/tradepartner/llm/",  # Phase 5, ADR 0008
}


def _on_tree(prefix: str) -> bool:
    target = REPO / prefix
    if prefix.endswith("/"):
        return target.is_dir()
    return any(target.parent.glob(target.name + "*"))


def test_every_order_path_module_requires_the_safety_review() -> None:
    src = REPO / "src" / "tradepartner"
    modules = [
        *(src / "execution").glob("*.py"),
        *(src / "adapters").glob("*broker*.py"),
        src / "adapters" / "alpaca_trading_raw.py",
        src / "cli_record.py",
        src / "errors.py",  # the kill-switch and halt-path error types
        REPO / "tests" / "test_ready_pr.py",  # its PLANNED_PREFIXES could hide a rename
    ]
    assert len(modules) > 10
    for m in modules:
        path = m.relative_to(REPO).as_posix()
        assert "safety-reviewer" in ready_pr.required_reviews([path]), path
    assert "safety-reviewer" in ready_pr.required_reviews(
        ["src/tradepartner/adapters/alpaca_broker.py", "src/tradepartner/execution/brokers.py"]
    )


def test_execution_modules_also_require_the_quant_audit() -> None:
    # plan.py, outcomes.py and lots.py compute quantities from store data (#381)
    modules = list((REPO / "src" / "tradepartner" / "execution").glob("*.py"))
    assert len(modules) > 10
    for m in modules:
        path = m.relative_to(REPO).as_posix()
        assert ready_pr.required_reviews([path]) == {"quant-auditor", "safety-reviewer"}, path


def test_merge_train_paths_require_the_safety_review() -> None:
    for path in (
        "scripts/merge_train.py",
        "tests/test_merge_train.py",
        ".github/rulesets/protect-main.json",
    ):
        assert "safety-reviewer" in ready_pr.required_reviews([path]), path


def test_procedures_folder_requires_the_safety_review() -> None:
    # owner-run procedures under ways-of-working (#1782)
    path = "docs/ways-of-working/procedures/example.md"
    assert "safety-reviewer" in ready_pr.required_reviews([path])


def test_kill_switch_page_requires_the_safety_review() -> None:
    # the dashboard's kill-switch override page and its test (#773, PR #771's safety review)
    for path in (
        "src/tradepartner/dashboard/override_page.py",
        "tests/dashboard/test_override_page.py",
    ):
        assert ready_pr.required_reviews([path]) == {"safety-reviewer"}, path


def test_dashboard_child_process_modules_require_their_reviews() -> None:
    # the Lab and book actions spawn child processes that write (#2304)
    both = {"quant-auditor", "safety-reviewer"}
    assert ready_pr.required_reviews(["src/tradepartner/dashboard/lab_run.py"]) == both
    assert ready_pr.required_reviews(["src/tradepartner/dashboard/book_actions.py"]) == {
        "safety-reviewer"
    }
    assert ready_pr.required_reviews(["src/tradepartner/dashboard/home_page.py"]) == set()


def test_moved_home_view_keeps_the_safety_review() -> None:
    # home_view was safety-reviewed under execution/; the move keeps that (#3659, #3727)
    assert ready_pr.required_reviews(["src/tradepartner/dashboard/home_view.py"]) == {
        "safety-reviewer"
    }


def test_every_review_prefix_exists_on_the_tree_unless_planned() -> None:
    # a rename must not silently disable the gate (#357: exec/ vs execution/)
    for prefix in (*ready_pr.QUANT_PREFIXES, *ready_pr.SAFETY_PREFIXES):
        if prefix not in PLANNED_PREFIXES:
            assert _on_tree(prefix), prefix
    for prefix in PLANNED_PREFIXES:
        assert not _on_tree(prefix), f"{prefix} exists now; drop it from PLANNED_PREFIXES"


def test_every_src_module_is_reviewed_unless_explicitly_exempt() -> None:
    """#3319: a new src module needs a review by default; exemptions are a visible list."""
    files = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "src"], check=True, capture_output=True, text=True
    ).stdout.split()
    modules = [f for f in files if f.endswith(".py")]
    assert len(modules) > 100
    unreviewed = [f for f in modules if not ready_pr.required_reviews([f])]
    assert set(unreviewed) <= set(ready_pr.NO_REVIEW_PATHS), (
        "these src files need a review prefix in scripts/ready_pr.py, or an entry in "
        "NO_REVIEW_PATHS: " + ", ".join(sorted(set(unreviewed) - set(ready_pr.NO_REVIEW_PATHS)))
    )
    for path in ready_pr.NO_REVIEW_PATHS:
        assert path in modules, f"{path} is gone; drop it from NO_REVIEW_PATHS"
        assert not ready_pr.required_reviews([path]), f"{path} is reviewed; drop the exemption"


def test_every_src_module_that_unwraps_a_secret_requires_the_safety_review() -> None:
    """#3319: secrets are never left to a quant-only review."""
    out = subprocess.run(
        ["git", "-C", str(REPO), "grep", "-l", "get_secret_value", "--", "src"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert len(out) > 5
    for path in out:
        assert "safety-reviewer" in ready_pr.required_reviews([path]), path


def test_research_repair_and_llm_input_paths_require_their_reviews() -> None:
    quant = {"quant-auditor"}
    for path in (
        "src/tradepartner/research/gates.py",
        "src/tradepartner/repair_form4_roles.py",
        "src/tradepartner/retract.py",
        "src/tradepartner/adapters/form4_route.py",
    ):
        assert ready_pr.required_reviews([path]) == quant, path
    assert ready_pr.required_reviews(["src/tradepartner/research/labeling/job.py"]) == {
        "quant-auditor",
        "safety-reviewer",
    }


def test_edgar_source_requires_the_quant_audit() -> None:
    # it fetches the filing text the store keeps (#382, owner decision 2026-10-04)
    assert ready_pr.required_reviews(["src/tradepartner/adapters/edgar_source.py"]) == {
        "quant-auditor"
    }


def test_review_prefixes_are_stems_so_a_config_split_stays_covered() -> None:
    # config-split T309: a split module keeps the review its parent file had
    both = {"quant-auditor", "safety-reviewer"}
    for name in ("config_data", "config_edgar", "config_backtest", "config_base", "ingest_edgar"):
        assert ready_pr.required_reviews([f"src/tradepartner/{name}.py"]) == both, name
    for path in (
        "src/tradepartner/health_rules.py",
        "src/tradepartner/adapters/edgar_insider_bulk.py",
    ):
        assert ready_pr.required_reviews([path]) == {"quant-auditor"}, path
    assert ready_pr.required_reviews(["src/tradepartner/cli_commands.py"]) == {"safety-reviewer"}


def test_uv_lock_requires_the_safety_review() -> None:
    # dependency pins, like pyproject.toml (#382)
    assert ready_pr.required_reviews(["uv.lock"]) == {"safety-reviewer"}


def test_gitignore_requires_no_review() -> None:
    # owner decision on #382: .gitignore gets no required reviewer
    assert ready_pr.required_reviews([".gitignore"]) == set()


def test_shared_list_guard_sees_only_added_bullets_under_the_list_heading() -> None:
    main = "## Done\n- a\n\n## Blocked\n- none\n"
    assert ready_pr.added_list_bullets(main, "## Done\n- a\n- b\n\n## Blocked\n", "## Done") == [
        "- b"
    ]
    assert ready_pr.added_list_bullets(main, "## Done\n- a\n\n## Blocked\n- x\n", "## Done") == []
    assert (
        ready_pr.added_list_bullets(main, "## Done\n\n## Blocked\n", "## Done") == []
    )  # fold trims
    assert ready_pr.is_fold(["docs/STATUS.md", "docs/status.d/1-a.md"], ["docs/status.d/1-a.md"])
    assert not ready_pr.is_fold(["docs/STATUS.md"], [])


def test_missing_fragments_needs_one_file_for_the_issue() -> None:
    assert ready_pr.missing_fragments("feat/69-x", ["src/a.py"]) == ["changelog.d/69-<slug>.md"]
    assert ready_pr.missing_fragments("feat/69-x", ["changelog.d/69-x.md"]) == []
    assert ready_pr.missing_fragments("docs/55-x", ["changelog.d/55-x.md"]) == []
    # The pre-#351 layout still counts during the transition.
    assert ready_pr.missing_fragments("docs/55-x", ["docs/status.d/55-x.md"]) == []
    assert ready_pr.missing_fragments("feat/69-x", ["changelog.d/70-x.md"]) == [
        "changelog.d/69-<slug>.md"
    ]
    assert ready_pr.missing_fragments("spike/x", []) == []


def test_checks_state_needs_the_exact_commit_and_completed_runs() -> None:
    hc = ready_pr.HeadChecks
    cr = ready_pr.CheckRun
    good = (cr("checks", "COMPLETED", "SUCCESS"), cr("claims", "COMPLETED", "SUCCESS"))
    assert ready_pr.checks_state(hc("abc", good), "abc") == "success"
    assert ready_pr.checks_state(hc("old", good), "abc") == "pending"
    assert ready_pr.checks_state(hc("abc", ()), "abc") == "pending"
    running = (cr("checks", "IN_PROGRESS", ""), cr("claims", "COMPLETED", "SUCCESS"))
    assert ready_pr.checks_state(hc("abc", running), "abc") == "pending"
    bad = (cr("checks", "COMPLETED", "FAILURE"), cr("claims", "COMPLETED", "SUCCESS"))
    assert ready_pr.checks_state(hc("abc", bad), "abc") == "failure"
    # #1112: `checks` now `needs:` other jobs, so its own check run can be missing from
    # the rollup while jobs it depends on have already finished green. That must read as
    # pending, not success, or a PR could be marked ready before pytest ever started.
    not_yet_queued = (
        cr("checks-fast", "COMPLETED", "SUCCESS"),
        cr("claims", "COMPLETED", "SUCCESS"),
    )
    assert ready_pr.checks_state(hc("abc", not_yet_queued), "abc") == "pending"
    # #1192: a draft's run reports its aggregator under another name and runs no shard;
    # green as it is, it is not the required `checks`, so the head is still pending.
    draft_run = (
        cr("checks-fast", "COMPLETED", "SUCCESS"),
        cr("pytest-shard", "COMPLETED", "SKIPPED"),
        cr("checks (draft, no shards)", "COMPLETED", "SUCCESS"),
        cr("claims", "COMPLETED", "SUCCESS"),
    )
    assert ready_pr.checks_state(hc("abc", draft_run), "abc") == "pending"
    full = (*draft_run, cr("checks", "COMPLETED", "SUCCESS"))
    assert ready_pr.checks_state(hc("abc", full), "abc") == "success"
    # The labelled full run cancels a draft run still going on the same head: that run's
    # cancelled jobs and its failed draft aggregator are superseded, not failures.
    cancelled_draft = (
        cr("checks-fast", "COMPLETED", "CANCELLED"),
        cr("claims", "COMPLETED", "CANCELLED"),
        cr("checks (draft, no shards)", "COMPLETED", "FAILURE"),
    )
    labelled = (
        cr("checks-fast", "COMPLETED", "SUCCESS"),
        cr("claims", "COMPLETED", "SUCCESS"),
        cr("pytest-shard (0)", "COMPLETED", "SUCCESS"),
    )
    assert ready_pr.checks_state(hc("abc", cancelled_draft), "abc") == "pending"
    assert ready_pr.checks_state(hc("abc", (*cancelled_draft, *labelled)), "abc") == "pending"
    done = (*cancelled_draft, *labelled, cr("checks", "COMPLETED", "SUCCESS"))
    assert ready_pr.checks_state(hc("abc", done), "abc") == "success"
    running = (*cancelled_draft, cr("checks-fast", "IN_PROGRESS", ""), *labelled[1:])
    assert (
        ready_pr.checks_state(hc("abc", (*running, cr("checks", "COMPLETED", "SUCCESS"))), "abc")
        == "pending"
    )
    # a cancel with nothing to supersede it, or a real failure next to a pass, still fails
    lone = (cr("pytest-shard (3)", "COMPLETED", "CANCELLED"), cr("checks", "COMPLETED", "FAILURE"))
    assert ready_pr.checks_state(hc("abc", lone), "abc") == "failure"
    lone_cancel = (cr("claims", "COMPLETED", "CANCELLED"), cr("checks", "COMPLETED", "SUCCESS"))
    assert ready_pr.checks_state(hc("abc", lone_cancel), "abc") == "failure"
    # a cancelled `checks` with nothing else of that name is its own state (#1201), unless
    # something on the head is still running (then a later run may supersede it)
    cancelled_full = (cr("checks", "COMPLETED", "CANCELLED"), cr("claims", "COMPLETED", "SUCCESS"))
    assert ready_pr.checks_state(hc("abc", cancelled_full), "abc") == "cancelled"
    still_going = (*cancelled_full, cr("checks-fast", "IN_PROGRESS", ""))
    assert ready_pr.checks_state(hc("abc", still_going), "abc") == "pending"
    later_green = (*cancelled_full, cr("checks", "COMPLETED", "SUCCESS"))
    assert ready_pr.checks_state(hc("abc", later_green), "abc") == "success"
    other_failed = (*cancelled_full, cr("pytest-shard (1)", "COMPLETED", "FAILURE"))
    assert ready_pr.checks_state(hc("abc", other_failed), "abc") == "failure"
    twice = (cr("checks", "COMPLETED", "FAILURE"), cr("checks", "COMPLETED", "SUCCESS"))
    assert ready_pr.checks_state(hc("abc", twice), "abc") == "failure"
    # #1254 review: only a cancelled run's *exact* name is excused by a same-named success.
    # A cancelled sibling shard is not excused by the other shards passing ...
    siblings = tuple(cr(f"pytest-shard ({i})", "COMPLETED", "SUCCESS") for i in range(8) if i != 3)
    cancelled_sibling = (
        *siblings,
        cr("pytest-shard (3)", "COMPLETED", "CANCELLED"),
        cr("checks", "COMPLETED", "SUCCESS"),
    )
    assert ready_pr.checks_state(hc("abc", cancelled_sibling), "abc") == "failure"
    # ... a lone cancelled bare matrix name with no full run on the head is never green ...
    lone_bare = (cr("pytest-shard", "COMPLETED", "CANCELLED"),)
    assert ready_pr.checks_state(hc("abc", lone_bare), "abc") == "pending"
    # ... and a non-matrix job is excused only by its own name, never by a matrix stem: a
    # cancelled `build (2)` is not the cancelled parent of a successful `build`.
    non_matrix = (
        cr("build (2)", "COMPLETED", "CANCELLED"),
        cr("build", "COMPLETED", "SUCCESS"),
        cr("checks", "COMPLETED", "SUCCESS"),
    )
    assert ready_pr.checks_state(hc("abc", non_matrix), "abc") == "failure"


@pytest.mark.parametrize(
    ("earlier", "latest", "expected"),
    [
        (("FAILURE", "COMPLETED"), ("SUCCESS", "COMPLETED"), "success"),
        (("SUCCESS", "COMPLETED"), ("FAILURE", "COMPLETED"), "failure"),
        (("SUCCESS", "COMPLETED"), ("", "IN_PROGRESS"), "pending"),
    ],
)
def test_checks_state_uses_latest_named_run(
    earlier: tuple[str, str], latest: tuple[str, str], expected: str
) -> None:
    cr = ready_pr.CheckRun
    runs = (
        cr("checks", earlier[1], earlier[0], 10, "2026-10-27T10:00:00Z"),
        cr("checks", latest[1], latest[0], 11, "2026-10-27T10:05:00Z"),
        cr("claims", "COMPLETED", "SUCCESS", 11, "2026-10-27T10:05:00Z"),
    )
    assert ready_pr.checks_state(ready_pr.HeadChecks("abc", runs), "abc") == expected
    reversed_checks = ready_pr.HeadChecks("abc", tuple(reversed(runs)))
    assert ready_pr.checks_state(reversed_checks, "abc") == expected


def test_checks_state_uses_start_time_for_reruns_of_one_workflow() -> None:
    cr = ready_pr.CheckRun
    runs = (
        cr("checks", "COMPLETED", "FAILURE", 10, "2026-10-27T10:00:00Z"),
        cr("checks", "COMPLETED", "SUCCESS", 10, "2026-10-27T10:05:00Z"),
    )
    assert ready_pr.checks_state(ready_pr.HeadChecks("abc", runs), "abc") == "success"


def test_a_cancelled_draft_shard_is_superseded_by_the_labelled_full_run() -> None:
    """#1254: a draft run cancelled by the labelled `ci:full` run leaves its matrix job as
    the bare ``pytest-shard`` (cancelled), while the full run reports its shards as
    ``pytest-shard (N)``. The stale cancel is superseded, not a failure, so the head is
    green once the full run's ``checks`` succeeds -- ready_pr must not report CI failure."""
    hc = ready_pr.HeadChecks
    cr = ready_pr.CheckRun
    cancelled_draft = (
        cr("checks-fast", "COMPLETED", "CANCELLED"),
        cr("claims", "COMPLETED", "CANCELLED"),
        cr("checks (draft, no shards)", "COMPLETED", "FAILURE"),
        cr("pytest-shard", "COMPLETED", "CANCELLED"),
    )
    full_run = (
        cr("checks-fast", "COMPLETED", "SUCCESS"),
        cr("claims", "COMPLETED", "SUCCESS"),
        *[cr(f"pytest-shard ({i})", "COMPLETED", "SUCCESS") for i in range(8)],
        cr("checks", "COMPLETED", "SUCCESS"),
    )
    assert ready_pr.checks_state(hc("abc", (*cancelled_draft, *full_run)), "abc") == "success"


def test_a_cancelled_check_with_a_different_name_is_superseded_by_a_later_success() -> None:
    """#1844: the draft run's cancelled `pytest-shard` and `claims-x` share no name with the
    full run's checks; a later workflow run's SUCCESS (by run_id only) excuses them.
    Unknown run_ids (0) cannot establish ordering, so no excusal occurs."""
    hc = ready_pr.HeadChecks
    cr = ready_pr.CheckRun
    draft = (
        cr("odd-job", "COMPLETED", "CANCELLED", 10, "2026-10-18T10:00:00Z"),
        cr("pytest-shard", "COMPLETED", "CANCELLED", 10, "2026-10-18T10:00:00Z"),
    )
    full = (
        cr("pytest-shard (0)", "COMPLETED", "SUCCESS", 11, "2026-10-18T10:05:00Z"),
        cr("checks", "COMPLETED", "SUCCESS", 11, "2026-10-18T10:05:00Z"),
    )
    assert ready_pr.checks_state(hc("abc", (*draft, *full)), "abc") == "success"
    # Unknown run_ids (0): cannot determine ordering, so cross-name excusal does not apply.
    by_time = (
        cr("odd-job", "COMPLETED", "CANCELLED", 0, "2026-10-18T10:00:00Z"),
        cr("checks", "COMPLETED", "SUCCESS", 0, "2026-10-18T10:05:00Z"),
    )
    assert ready_pr.checks_state(hc("abc", by_time), "abc") == "failure"


def test_failed_aggregator_from_cancelled_1856_run_waits_for_newer_full_run() -> None:
    """#1856: attempt 1's `checks` was FAILURE even though checks-fast was CANCELLED.

    Names, run ids, and start times are from runs 39272389919 and 39272458314
    on 612089c5; attempt 1 was later rerun, replacing its check-run conclusions.
    """
    cr = ready_pr.CheckRun
    old = (
        cr("claims", "COMPLETED", "SUCCESS", 39272389919, "2026-10-19T14:49:17Z"),
        cr("scope", "COMPLETED", "SUCCESS", 39272389919, "2026-10-19T14:49:17Z"),
        cr("checks-fast", "COMPLETED", "CANCELLED", 39272389919, "2026-10-19T14:49:17Z"),
        cr("pytest-shard", "COMPLETED", "SKIPPED", 39272389919, "2026-10-19T14:49:25Z"),
        cr("checks", "COMPLETED", "FAILURE", 39272389919, "2026-10-19T14:50:00Z"),
    )
    newer = (
        cr("scope", "COMPLETED", "SUCCESS", 39272458314, "2026-10-19T14:50:15Z"),
        cr("claims", "COMPLETED", "SUCCESS", 39272458314, "2026-10-19T14:50:15Z"),
        cr("checks-fast", "IN_PROGRESS", "", 39272458314, "2026-10-19T14:50:15Z"),
        cr("pytest-shard", "COMPLETED", "SKIPPED", 39272458314, "2026-10-19T14:50:24Z"),
    )
    sha = "612089c5afa6f2793f2bf146b97ee01d624797d6"
    hc = ready_pr.HeadChecks
    assert ready_pr.checks_state(hc(sha, old), sha) == "failure"
    assert ready_pr.checks_state(hc(sha, (*old, *newer)), sha) == "pending"
    before_aggregator = (
        *newer[:2],
        cr("checks-fast", "COMPLETED", "SUCCESS", 39272458314, "2026-10-19T14:50:15Z"),
        *newer[3:],
    )
    assert ready_pr.checks_state(hc(sha, (*old, *before_aggregator)), sha) == "pending"
    green = (
        *newer[:2],
        cr("checks-fast", "COMPLETED", "SUCCESS", 39272458314, "2026-10-19T14:50:15Z"),
        *newer[3:],
        cr("checks", "COMPLETED", "SUCCESS", 39272458314, "2026-10-19T14:51:17Z"),
    )
    assert ready_pr.checks_state(hc(sha, (*old, *green)), sha) == "success"


def test_a_cancelled_check_with_no_later_success_still_fails() -> None:
    hc = ready_pr.HeadChecks
    cr = ready_pr.CheckRun
    earlier_success_only = (
        cr("odd-job", "COMPLETED", "CANCELLED", 12, "2026-10-18T10:10:00Z"),
        cr("checks", "COMPLETED", "SUCCESS", 11, "2026-10-18T10:05:00Z"),
    )
    assert ready_pr.checks_state(hc("abc", earlier_success_only), "abc") == "failure"
    # #1201 with run ids: a cancelled full-run `checks` followed by a later draft run's
    # successes stays `cancelled` (re-triggered), not `pending`.
    full_cancelled_by_draft = (
        cr("checks", "COMPLETED", "CANCELLED", 20, "2026-10-18T11:00:00Z"),
        cr("claims", "COMPLETED", "SUCCESS", 21, "2026-10-18T11:01:00Z"),
    )
    assert ready_pr.checks_state(hc("abc", full_cancelled_by_draft), "abc") == "cancelled"
    unordered = (
        cr("odd-job", "COMPLETED", "CANCELLED"),
        cr("checks", "COMPLETED", "SUCCESS"),
    )
    assert ready_pr.checks_state(hc("abc", unordered), "abc") == "failure"


def test_cross_name_excusal_requires_different_later_run_id() -> None:
    """Cross-name rule (#1844): a cancelled check is excused only by a SUCCESS in a
    *different, later* workflow run (by run_id). Same run_id with later start time
    does NOT excuse it — the cancelled check never passed in that run."""
    hc = ready_pr.HeadChecks
    cr = ready_pr.CheckRun
    # Same workflow run (run_id=10): cancelled `claims` at 10:00, successful `checks` at 10:05.
    # The cross-name rule must NOT excuse `claims` because it's the same run.
    same_run = (
        cr("claims", "COMPLETED", "CANCELLED", 10, "2026-10-18T10:00:00Z"),
        cr("checks", "COMPLETED", "SUCCESS", 10, "2026-10-18T10:05:00Z"),
    )
    assert ready_pr.checks_state(hc("abc", same_run), "abc") == "failure"
    # Different run_id (11 > 10): cancelled `claims` in run 10, successful `checks` in run 11.
    # This SHOULD be excused by the cross-name rule.
    later_run = (
        cr("claims", "COMPLETED", "CANCELLED", 10, "2026-10-18T10:00:00Z"),
        cr("checks", "COMPLETED", "SUCCESS", 11, "2026-10-18T10:05:00Z"),
    )
    assert ready_pr.checks_state(hc("abc", later_run), "abc") == "success"
    # Unknown run_id (0): cannot determine ordering, so no excusal.
    unknown_run_id = (
        cr("claims", "COMPLETED", "CANCELLED", 0, "2026-10-18T10:00:00Z"),
        cr("checks", "COMPLETED", "SUCCESS", 0, "2026-10-18T10:05:00Z"),
    )
    assert ready_pr.checks_state(hc("abc", unknown_run_id), "abc") == "failure"


# ── the flow, on a fake runner ──────────────────────────────────────────────────


class FakeRunner:
    def __init__(
        self,
        *,
        branch: str = "feat/69-x",
        contains_main: bool = True,
        merge_ok: bool = True,
        conflicted: dict[str, str] | None = None,
        touched: Sequence[str] = (
            "src/tradepartner/store/asof.py",
            "docs/status.d/69-x.md",
            "changelog.d/69-x.md",
        ),
        deleted: Sequence[str] = (),
        main_files: dict[str, str] | None = None,
        body: str = BODY_OK,
        comments: Sequence[str] = ("quant-auditor: PASS\nreviewed at abc1234def",),
        checks_after: Sequence[str | tuple[ready_pr.CheckRun, ...]] = ("success",),
        draft: bool = True,
        dirty: bool = False,
        test_sources: dict[str, str] | None = None,
        src_sources: dict[str, str] | None = None,
        review_sha_ancestor: bool = True,
        since_review_touched: Sequence[str] = (),
        own_patch_at_review: str = "+a",
        own_patch_at_head: str = "+a",
        numstat: str = "1\t1\tx",
        same_blob: bool = False,
        issue_labels: Sequence[str] = (),
    ) -> None:
        self.branch = branch
        self._issue_labels = tuple(issue_labels)
        self.contains_main = contains_main
        self.merge_ok = merge_ok
        self.files = dict(conflicted or {})
        self.touched = list(touched)
        self.deleted = list(deleted)
        self.main_files = dict(main_files or {})
        self._pr = ready_pr.Pr(69, "feat/69-x", "main", draft, body, tuple(comments))
        self.checks_after = list(checks_after)
        self.dirty = dirty
        self.test_sources = dict(test_sources or {})
        self.src_sources = dict(src_sources or {})
        self.review_sha_ancestor = review_sha_ancestor
        self.since_review_touched = list(since_review_touched)
        self.own_patch_at_review = own_patch_at_review
        self.own_patch_at_head = own_patch_at_head
        self.numstat = numstat
        self.same_blob = same_blob
        self.calls: list[tuple[str, ...]] = []
        self.checks_run: list[tuple[str, ...]] = []
        self.readied: list[int] = []
        self.pushed: list[str] = []
        self.events: list[str] = []
        self.labelled: list[tuple[int, str]] = []
        self.unlabelled: list[tuple[int, str]] = []
        self.edited_bodies: list[tuple[int, str]] = []

    def git(self, *args: str) -> str:
        self.calls.append(("git", *args))
        match args:
            case ("rev-parse", "--abbrev-ref", "HEAD"):
                return self.branch
            case ("status", "--porcelain"):
                return "M x" if self.dirty else ""
            case ("diff", "--name-only", "--diff-filter=U"):
                return "\n".join(self.files)
            case ("diff", "--name-only", "--diff-filter=D", _) | (
                "diff",
                "--no-renames",
                "--name-only",
                "--diff-filter=D",
                _,
            ):
                return "\n".join(self.deleted)
            case ("diff", "--no-renames", "--name-only", "-z", spec) if "..." in spec:
                return "\0".join(self.touched) + "\0"
            case ("show", spec):
                return self.main_files[spec.split(":", 1)[1]]
            case ("rev-parse", "HEAD"):
                return "abc1234def"
            case ("ls-tree", ref, "--", _):
                return "same" if self.same_blob else f"blob-{ref}"
            case ("diff", "--numstat", _, _, "--", _):
                return self.numstat
            case ("diff", "--no-renames", spec, "--", _):
                if spec.endswith("...HEAD"):
                    return self.own_patch_at_head
                return self.own_patch_at_review
            case ("diff", "--no-renames", "--name-only", "-z", _):
                return "\0".join(self.since_review_touched) + "\0"
            case ("ls-files", "tests"):
                return "\n".join([*self.test_sources, "tests/fixtures/a.json"])
            case ("ls-files", "src"):
                return "\n".join(self.src_sources)
            case ("push", *_):
                self.pushed.append(args[-1])
                self.events.append("push")
        return ""

    def git_ok(self, *args: str) -> bool:
        self.calls.append(("git_ok", *args))
        if args[0] == "merge-base":
            if args[2] != "origin/main":
                return self.review_sha_ancestor
            return self.contains_main
        if "merge" in args:
            return self.merge_ok
        if args[0] == "cat-file":
            return args[-1].split(":", 1)[1] in self.main_files
        return True

    def run_check(self, cmd: Sequence[str]) -> bool:
        self.checks_run.append(tuple(cmd))
        return True

    def read(self, path: str) -> str:
        if path in self.test_sources:
            return self.test_sources[path]
        if path in self.src_sources:
            return self.src_sources[path]
        if path not in self.files and path.startswith("changelog.d/"):
            return "- #69 done (PR #70)\n### Added\n- x (#69)\n"
        return self.files[path]

    def write(self, path: str, text: str) -> None:
        self.files[path] = text

    def pr(self, number: int) -> ready_pr.Pr:
        return self._pr

    def edit_body(self, number: int, body: str) -> None:
        self.edited_bodies.append((number, body))

    def issue_labels(self, number: int) -> tuple[str, ...]:
        return self._issue_labels

    def head_checks(self, number: int) -> ready_pr.HeadChecks:
        self.events.append("wait")
        state = self.checks_after.pop(0) if self.checks_after else "success"
        if not isinstance(state, str):  # a scripted rollup, passed through as is
            return ready_pr.HeadChecks("abc1234def", state)
        run = ready_pr.CheckRun(
            "checks", "COMPLETED", "SUCCESS" if state == "success" else "FAILURE"
        )
        if state == "pending":
            return ready_pr.HeadChecks("older", ())
        return ready_pr.HeadChecks("abc1234def", (run,))

    def mark_ready(self, number: int) -> None:
        self.readied.append(number)
        self.events.append("ready")

    def add_label(self, number: int, label: str) -> None:
        self.labelled.append((number, label))
        self.events.append("label")

    def remove_label(self, number: int, label: str) -> None:
        self.unlabelled.append((number, label))
        self.events.append("unlabel")

    def sleep(self, seconds: float) -> None:
        pass


def test_happy_path_pushes_waits_and_marks_ready() -> None:
    r = FakeRunner(checks_after=["pending", "success"])
    assert ready_pr.ready(r, 69, poll_s=0) == 0
    assert r.pushed == ["HEAD:feat/69-x"]
    assert r.readied == [69]
    assert [c[-1] for c in r.checks_run] == [".", ".", "mypy", "check", BUDGET, STATIC_CHECK[-1]]


def test_a_draft_gets_the_full_ci_label_before_its_push_and_ready_after_green() -> None:
    # #1192: a draft's own CI skips the shards and never reports `checks`, so ready_pr
    # labels it ci:full once GitHub shows the pushed head (the label's run is then the full
    # one on that head), waits for that run, and only then marks the PR ready.
    r = FakeRunner(checks_after=["pending", "success", "pending", "success"])
    assert ready_pr.ready(r, 69, poll_s=0) == 0
    assert r.labelled == [(69, "ci:run")]
    assert r.events == ["push", "wait", "wait", "label", "wait", "wait", "ready"]


def test_a_head_github_never_shows_gets_no_label() -> None:
    r = FakeRunner(checks_after=["pending"] * 5)
    with pytest.raises(ready_pr.ReadyError, match="head is not abc1234 on GitHub yet"):
        ready_pr.ready(r, 69, poll_s=0, timeout_s=0)
    assert r.labelled == [] and r.readied == []


CANCELLED_FULL = (
    ready_pr.CheckRun("checks", "COMPLETED", "CANCELLED"),
    ready_pr.CheckRun("claims", "COMPLETED", "SUCCESS"),
)


def test_a_cancelled_full_run_is_retriggered_once_then_goes_green() -> None:
    # #1201: a draft run created after the ci:full run cancelled it. ready_pr removes and
    # re-adds the label once instead of reporting a CI failure; green is still only a
    # completed, successful `checks` on the exact head.
    r = FakeRunner(checks_after=["success", CANCELLED_FULL, "pending", "success"])
    assert ready_pr.ready(r, 69, poll_s=0, retrigger_grace_s=0) == 0
    assert r.labelled == [(69, "ci:run"), (69, "ci:run")]
    assert r.unlabelled == [(69, "ci:run")]
    assert r.readied == [69]


def test_a_second_cancel_fails_and_never_marks_ready() -> None:
    r = FakeRunner(checks_after=["success", CANCELLED_FULL, CANCELLED_FULL, CANCELLED_FULL])
    with pytest.raises(ready_pr.ReadyError, match="CI cancelled"):
        ready_pr.ready(r, 69, poll_s=0, retrigger_grace_s=0)
    assert r.unlabelled == [(69, "ci:run")] and r.readied == []


def test_the_old_cancelled_run_is_tolerated_while_the_retrigger_starts() -> None:
    r = FakeRunner(checks_after=["success", CANCELLED_FULL, CANCELLED_FULL, "success"])
    assert ready_pr.ready(r, 69, poll_s=0, retrigger_grace_s=3600) == 0
    assert r.readied == [69]


def test_a_failed_full_run_leaves_the_draft_a_draft() -> None:
    r = FakeRunner(checks_after=["success", "failure"])
    with pytest.raises(ready_pr.ReadyError, match="CI failure"):
        ready_pr.ready(r, 69, poll_s=0)
    assert r.labelled == [(69, "ci:run")]
    assert r.readied == []


def test_no_label_on_a_ready_pr_or_a_draft_that_already_has_it() -> None:
    r = FakeRunner(draft=False)
    assert ready_pr.ready(r, 69, poll_s=0) == 0
    assert r.labelled == [] and r.readied == []
    r = FakeRunner()
    r._pr = ready_pr.Pr(69, "feat/69-x", "main", True, BODY_OK, r._pr.comments, ("ci:full",))
    assert ready_pr.ready(r, 69, poll_s=0) == 0
    assert r.labelled == [] and r.readied == [69]
    assert r.events == ["push", "wait", "ready"]


def test_dry_run_labels_nothing() -> None:
    r = FakeRunner()
    assert ready_pr.ready(r, 69, dry_run=True) == 0
    assert r.labelled == [] and r.pushed == []


def test_wrong_branch_main_branch_and_dirty_tree_stop_early() -> None:
    with pytest.raises(ready_pr.ReadyError, match="checkout is on"):
        ready_pr.ready(FakeRunner(branch="main"), 69)
    r = FakeRunner(branch="main")
    r._pr = ready_pr.Pr(69, "main", "main", True, BODY_OK, ())
    with pytest.raises(ready_pr.ReadyError, match="feature branches"):
        ready_pr.ready(r, 69)
    assert not [c for c in r.calls if c[0] == "git" and c[1] in ("push", "merge", "commit")]
    with pytest.raises(ready_pr.ReadyError, match="not clean"):
        ready_pr.ready(FakeRunner(dirty=True), 69)


def test_append_conflict_in_shared_files_is_resolved_and_committed() -> None:
    r = FakeRunner(
        contains_main=False,
        merge_ok=False,
        conflicted={"docs/STATUS.md": APPEND_CONFLICT},
    )
    assert ready_pr.ready(r, 69, dry_run=True) == 0
    assert (
        "git_ok",
        "-c",
        "merge.conflictStyle=diff3",
        "merge",
        "--no-edit",
        "origin/main",
    ) in r.calls
    assert "<<<<<<<" not in r.files["docs/STATUS.md"]
    assert ("git", "add", "docs/STATUS.md") in r.calls
    assert ("git", "commit", "--no-edit") in r.calls
    assert r.pushed == []


def test_real_conflict_aborts_the_merge() -> None:
    r = FakeRunner(
        contains_main=False, merge_ok=False, conflicted={"docs/STATUS.md": REAL_CONFLICT}
    )
    with pytest.raises(ready_pr.ReadyError, match="resolve by hand"):
        ready_pr.ready(r, 69)
    assert ("git", "merge", "--abort") in r.calls
    r = FakeRunner(
        contains_main=False, merge_ok=False, conflicted={"src/tradepartner/x.py": "<<<<<<< HEAD"}
    )
    with pytest.raises(ready_pr.ReadyError, match=r"conflicts in src/tradepartner/x\.py"):
        ready_pr.ready(r, 69)
    assert ("git", "merge", "--abort") in r.calls
    # modify/delete: the file has no markers, so nothing is resolved or staged
    r = FakeRunner(contains_main=False, merge_ok=False, conflicted={"CHANGELOG.md": "- ours\n"})
    with pytest.raises(ready_pr.ReadyError, match="without markers"):
        ready_pr.ready(r, 69)
    assert ("git", "merge", "--abort") in r.calls
    assert ("git", "add", "CHANGELOG.md") not in r.calls


def test_added_done_bullets_need_fragments_unless_fold_or_flag() -> None:
    main = "## Recently done\n- a\n\n## Blocked\n- none\n"
    frags = ["changelog.d/69-x.md"]
    added = FakeRunner(
        touched=["docs/STATUS.md", *frags],
        main_files={"docs/STATUS.md": main},
        conflicted={"docs/STATUS.md": "## Recently done\n- a\n- mine\n\n## Blocked\n- none\n"},
    )
    with pytest.raises(ready_pr.ReadyError, match="adds lines to the shared lists"):
        ready_pr.ready(added, 69, dry_run=True)
    assert ready_pr.ready(added, 69, dry_run=True, allow_shared_files=True) == 0

    blocked_only = FakeRunner(
        touched=["docs/STATUS.md", *frags],
        main_files={"docs/STATUS.md": main},
        conflicted={"docs/STATUS.md": "## Recently done\n- a\n\n## Blocked\n- waiting on T3\n"},
    )
    assert ready_pr.ready(blocked_only, 69, dry_run=True) == 0

    fold = FakeRunner(
        touched=["docs/STATUS.md", "changelog.d/1-a.md", *frags],
        deleted=["changelog.d/1-a.md"],
        main_files={"docs/STATUS.md": main},
        conflicted={"docs/STATUS.md": "## Recently done\n- a\n- folded\n\n## Blocked\n- none\n"},
    )
    assert ready_pr.ready(fold, 69, dry_run=True) == 0

    no_main_file = FakeRunner(touched=["CHANGELOG.md", *frags], conflicted={"CHANGELOG.md": "x"})
    assert ready_pr.ready(no_main_file, 69, dry_run=True) == 0


def test_missing_fragment_stops_the_run() -> None:
    r = FakeRunner(touched=["src/tradepartner/store/asof.py"])
    with pytest.raises(ready_pr.ReadyError, match=r"changelog\.d/69-<slug>\.md"):
        ready_pr.ready(r, 69, dry_run=True)


def test_template_issue_and_reviews_are_enforced() -> None:
    with pytest.raises(ready_pr.ReadyError, match="unticked"):
        ready_pr.ready(FakeRunner(body=BODY_OK + "- [ ] later\n"), 69, dry_run=True)
    with pytest.raises(ready_pr.ReadyError, match="Closes #69"):
        ready_pr.ready(FakeRunner(body=BODY_OK.replace("#69", "#68")), 69, dry_run=True)
    with pytest.raises(ready_pr.ReadyError, match="quant-auditor"):
        ready_pr.ready(FakeRunner(comments=()), 69, dry_run=True)
    with pytest.raises(ready_pr.ReadyError, match="quant-auditor"):
        ready_pr.ready(FakeRunner(comments=("quant-auditor ran, looks fine",)), 69, dry_run=True)


def test_reviewer_box_is_ticked_from_latest_pass_comments_and_only_that_line_changes() -> None:
    box = "- [ ] The reviewers `scripts/ready_pr.py` requires (`quant-auditor`) ran"
    body = BODY_OK + box + "\nLeave this text untouched.\n"
    r = FakeRunner(
        body=body,
        touched=["src/tradepartner/adapters/edgar.py", "changelog.d/69-x.md"],
        comments=(
            "quant-auditor: FAIL\nreviewed at 1111111111111111",
            "quant-auditor: PASS\nreviewed at 123456789abcdef0",
            "safety-reviewer: PASS\nreviewed at abcdef0123456789",
        ),
    )
    assert ready_pr.ready(r, 69, wait=False) == 0
    assert r.edited_bodies == [
        (
            69,
            body.replace(
                box,
                "- [x] The reviewers `scripts/ready_pr.py` requires (`quant-auditor`) ran; "
                "quant-auditor: PASS at 12345678; safety-reviewer: PASS at abcdef01",
            ),
        )
    ]


@pytest.mark.parametrize(
    "box",
    [
        "- [ ] safety-reviewer SHOULD FIX items fixed and re-run",
        "- [ ] Owner reviewer sign-off required",
        "- [ ] code-reviewer agreed",
    ],
)
def test_author_added_reviewer_boxes_are_not_ticked(box: str) -> None:
    r = FakeRunner(
        body=BODY_OK + box + "\n",
        comments=("quant-auditor: PASS\nreviewed at abc1234def",),
    )
    with pytest.raises(ready_pr.ReadyError, match="PR body still has unticked boxes"):
        ready_pr.ready(r, 69, dry_run=True)
    assert r.edited_bodies == []


def test_two_template_reviewer_lines_are_not_ticked() -> None:
    r = FakeRunner(
        body=BODY_OK + TEMPLATE_BOX + "\n" + TEMPLATE_BOX + "\n",
        comments=("quant-auditor: PASS\nreviewed at abc1234def",),
    )
    with pytest.raises(ready_pr.ReadyError, match="PR body still has unticked boxes"):
        ready_pr.ready(r, 69, dry_run=True)
    assert r.edited_bodies == []


def test_template_line_quoted_in_a_code_fence_is_left_alone() -> None:
    body = BODY_OK + "```\n" + TEMPLATE_BOX + "\n```\n" + TEMPLATE_BOX + "\n"
    r = FakeRunner(body=body, comments=("quant-auditor: PASS\nreviewed at abc1234def",))
    assert ready_pr.ready(r, 69, wait=False) == 0
    assert r.edited_bodies == [
        (
            69,
            BODY_OK
            + "```\n"
            + TEMPLATE_BOX
            + "\n```\n"
            + TEMPLATE_BOX.replace("- [ ]", "- [x]")
            + "; quant-auditor: PASS at abc1234d\n",
        )
    ]


@pytest.mark.parametrize("tail", ["", "~~~\n"])
def test_unclosed_fence_fails_closed_even_with_unticked_box(tail: str) -> None:
    body = BODY_OK + "```\n" + "- [ ] Complete the checklist\n" + tail
    r = FakeRunner(body=body)
    with pytest.raises(ready_pr.ReadyError, match="unclosed code fence"):
        ready_pr.ready(r, 69, dry_run=True)


@pytest.mark.parametrize("line", ["    ```", "```inline```"])
def test_non_fence_backticks_do_not_hide_unticked_boxes(line: str) -> None:
    r = FakeRunner(body=BODY_OK + line + "\n- [ ] Complete the checklist\n")
    with pytest.raises(ready_pr.ReadyError, match="unticked boxes"):
        ready_pr.ready(r, 69, dry_run=True)


@pytest.mark.parametrize("path", ["docs/runbooks/café.md", 'docs/runbooks/café"one.md'])
def test_real_git_non_ascii_path_makes_review_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("config", "core.quotePath", "true")
    git("commit", "--allow-empty", "-m", "base")
    git("switch", "-c", "feature")
    file = tmp_path / path
    file.parent.mkdir(parents=True)
    file.write_text("first\n")
    git("add", path)
    git("commit", "-m", "reviewed")
    reviewed_sha = git("rev-parse", "HEAD")
    file.write_text("second\n")
    git("add", path)
    git("commit", "-m", "changed")
    runner = ready_pr.ShellRunner(tmp_path)
    assert ready_pr.own_changes_since(runner, "main", reviewed_sha, [path]) == [path]


def test_real_git_c_quoted_touched_path_makes_the_review_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3885: `touched` may hold a path `--name-only` C-quotes (merge_train's `pr_data`
    reads the PR's paths that way), while `own_changes_since` lists raw `-z` names. The
    path changed after the review, so it must count as changed (fail closed)."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    path = 'scripts/a"b.py'
    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("config", "core.quotePath", "true")
    git("commit", "--allow-empty", "-m", "base")
    git("switch", "-c", "feature")
    file = tmp_path / path
    file.parent.mkdir(parents=True)
    file.write_text("first\n")
    git("add", path)
    git("commit", "-m", "reviewed")
    reviewed_sha = git("rev-parse", "HEAD")
    file.write_text("second\n")
    git("add", path)
    git("commit", "-m", "changed")
    quoted = git(
        "-c", "core.quotePath=false", "diff", "--no-renames", "--name-only", "main"
    ).strip()
    assert quoted == '"scripts/a\\"b.py"'  # git C-quotes a `"` even with quotePath=false
    runner = ready_pr.ShellRunner(tmp_path)
    assert ready_pr.own_changes_since(runner, "main", reviewed_sha, [quoted]) == [quoted]
    unresolved = '"scripts/a\\12x.py"'  # malformed escape: cannot be resolved, fail closed
    assert ready_pr.own_changes_since(runner, "main", reviewed_sha, [unresolved]) == [unresolved]
    # reviewed at head: a well-formed quoted path that did not change is not stale
    head_sha = git("rev-parse", "HEAD")
    assert ready_pr.own_changes_since(runner, "main", head_sha, [quoted]) == []
    # duplicates in `touched` are reported once
    assert ready_pr.own_changes_since(runner, "main", reviewed_sha, [quoted, quoted]) == [quoted]


def test_a_quoted_path_gating_a_reviewer_is_stale_on_a_change_after_the_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3885, through `review_covers_head`: `required_reviews` must still gate a quoted
    `src/` path, and `own_changes_since` must see it change."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    path = 'src/tradepartner/picks/a"b.py'
    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("commit", "--allow-empty", "-m", "base")
    git("switch", "-c", "feature")
    file = tmp_path / path
    file.parent.mkdir(parents=True)
    file.write_text("first\n")
    git("add", path)
    git("commit", "-m", "reviewed")
    reviewed_sha = git("rev-parse", "HEAD")
    file.write_text("second\n")
    git("add", path)
    git("commit", "-m", "changed")
    quoted = git(
        "-c", "core.quotePath=false", "diff", "--no-renames", "--name-only", "main"
    ).strip()
    required = ready_pr.required_reviews([quoted])
    assert required == {"quant-auditor", "safety-reviewer"}
    runner = ready_pr.ShellRunner(tmp_path)
    reviewed_at = dict.fromkeys(required, reviewed_sha)
    assert ready_pr.review_covers_head(runner, "main", required, reviewed_at, [quoted]) == (
        sorted(required)
    )


def test_c_unquote_reads_git_c_quoted_names() -> None:
    """#3885: git's C-quoting, decoded by escapes only, so UTF-8 bytes survive."""
    assert ready_pr._c_unquote("plain/a.py") == "plain/a.py"
    assert ready_pr._c_unquote('"scripts/a\\"b.py"') == 'scripts/a"b.py'
    assert ready_pr._c_unquote('"docs/café\\"x.md"') == 'docs/café"x.md'
    assert ready_pr._c_unquote('"a\\tb\\n"') == "a\tb\n"
    assert ready_pr._c_unquote('"a\\t\\001\\101"') == "a\t\x01A"
    assert ready_pr._c_unquote('"a\\ooo\\101"') == '"a\\ooo\\101"'  # no `\o`: not git's
    assert ready_pr._c_unquote('"half"') == "half"  # git only quotes a name needing it


def test_c_unquote_leaves_a_malformed_escape_unchanged() -> None:
    """#3885: a bad `\\ooo` is not decoded, so the caller sees it as changed and fails closed."""
    assert ready_pr._c_unquote('"a\\12x"') == '"a\\12x"'  # not three octal digits
    assert ready_pr._c_unquote('"a\\777"') == '"a\\777"'  # past 255, not a byte


def test_main_merged_after_review_does_not_make_the_review_stale() -> None:
    """Paths main brought in since the review are not the PR's own changes."""
    r = FakeRunner(
        body=BODY_OK + TEMPLATE_BOX + "\n",
        touched=["src/tradepartner/store/asof.py", "changelog.d/69-x.md"],
        comments=("quant-auditor: PASS\nreviewed at abc1234def",),
        since_review_touched=["src/tradepartner/backtest/engine.py"],
    )
    assert ready_pr.ready(r, 69, wait=False) == 0
    assert len(r.edited_bodies) == 1


def test_main_merge_into_a_file_the_pr_also_edits_is_not_stale() -> None:
    """Same own patch at the review and at head (only context or line numbers moved)."""
    r = FakeRunner(
        body=BODY_OK + TEMPLATE_BOX + "\n",
        comments=("quant-auditor: PASS\nreviewed at abc1234def",),
        since_review_touched=["src/tradepartner/store/asof.py"],
        own_patch_at_review="@@ -1 +1 @@\n-a\n+b",
        own_patch_at_head="@@ -9 +9 @@\n-a\n+b",
    )
    assert ready_pr.ready(r, 69, wait=False) == 0


def test_plan_conflict_resolution_or_tick_is_not_stale() -> None:
    r = FakeRunner(
        body=BODY_OK + TEMPLATE_BOX + "\n",
        touched=["src/tradepartner/store/asof.py", "docs/plans/p.md", "changelog.d/69-x.md"],
        comments=("quant-auditor: PASS\nreviewed at abc1234def",),
        since_review_touched=["docs/plans/p.md", "changelog.d/69-x.md"],
        own_patch_at_review="+a",
        own_patch_at_head="+different",  # would be stale if the path counted
    )
    assert ready_pr.ready(r, 69, wait=False) == 0


def test_a_new_own_src_change_after_the_review_is_stale() -> None:
    r = FakeRunner(
        body=BODY_OK + TEMPLATE_BOX + "\n",
        comments=("quant-auditor: PASS\nreviewed at abc1234def",),
        since_review_touched=["src/tradepartner/store/asof.py"],
        own_patch_at_review="+a",
        own_patch_at_head="+a\n+new",
    )
    with pytest.raises(ready_pr.ReadyError, match="review no longer covers"):
        ready_pr.ready(r, 69, dry_run=True)


def test_a_gated_docs_path_change_after_the_review_is_stale() -> None:
    """docs/runbooks/ is a SAFETY prefix; it must not be treated as neutral docs."""
    r = FakeRunner(
        body=BODY_OK + TEMPLATE_BOX + "\n",
        touched=["docs/runbooks/kill-switch.md", "changelog.d/69-x.md"],
        comments=("safety-reviewer: PASS\nreviewed at abc1234def",),
        since_review_touched=["docs/runbooks/kill-switch.md"],
        own_patch_at_head="+rewritten",
    )
    with pytest.raises(ready_pr.ReadyError, match="review no longer covers"):
        ready_pr.ready(r, 69, dry_run=True)


def test_a_changed_binary_fixture_after_the_review_is_stale() -> None:
    r = FakeRunner(
        body=BODY_OK + TEMPLATE_BOX + "\n",
        touched=["tests/fixtures/edgar/a.gz", "changelog.d/69-x.md"],
        comments=("safety-reviewer: PASS\nreviewed at abc1234def",),
        since_review_touched=["tests/fixtures/edgar/a.gz"],
        numstat="-\t-\ttests/fixtures/edgar/a.gz",
    )
    with pytest.raises(ready_pr.ReadyError, match="review no longer covers"):
        ready_pr.ready(r, 69, dry_run=True)


def test_an_identical_blob_is_not_stale_and_a_moved_hunk_is() -> None:
    same = FakeRunner(
        body=BODY_OK + TEMPLATE_BOX + "\n",
        comments=("quant-auditor: PASS\nreviewed at abc1234def",),
        since_review_touched=["src/tradepartner/store/asof.py"],
        own_patch_at_head="+changed",
        same_blob=True,
    )
    assert ready_pr.ready(same, 69, wait=False) == 0
    moved = FakeRunner(
        body=BODY_OK + TEMPLATE_BOX + "\n",
        comments=("quant-auditor: PASS\nreviewed at abc1234def",),
        since_review_touched=["src/tradepartner/store/asof.py"],
        own_patch_at_review="@@ -1,3 +1,4 @@ def f():\n+x",
        own_patch_at_head="@@ -9,3 +9,4 @@ def g():\n+x",
    )
    with pytest.raises(ready_pr.ReadyError, match="review no longer covers"):
        ready_pr.ready(moved, 69, dry_run=True)


def test_another_unticked_box_still_refuses_without_editing() -> None:
    r = FakeRunner(body=BODY_OK + f"{TEMPLATE_BOX}\n- [ ] Update reviewer docs\n")
    with pytest.raises(ready_pr.ReadyError, match="PR body still has unticked boxes"):
        ready_pr.ready(r, 69, dry_run=True)
    assert r.edited_bodies == []


@pytest.mark.parametrize(
    "comments", [(), ("quant-auditor: FAIL",), ("quant-auditor: PASS", "quant-auditor: FAIL")]
)
def test_reviewer_box_with_missing_or_failed_review_refuses_with_reviews_message(
    comments: tuple[str, ...],
) -> None:
    r = FakeRunner(body=BODY_OK + TEMPLATE_BOX + "\n", comments=comments)
    with pytest.raises(ready_pr.ReadyError, match="run these reviews"):
        ready_pr.ready(r, 69, dry_run=True)
    assert r.edited_bodies == []


def test_reviewer_box_with_no_required_reviews_is_ticked_as_na() -> None:
    body = BODY_OK + TEMPLATE_BOX + "\n"
    r = FakeRunner(body=body, touched=["docs/x.md", "changelog.d/69-x.md"], comments=())
    assert ready_pr.ready(r, 69, wait=False) == 0
    assert r.edited_bodies == [
        (69, body.replace(TEMPLATE_BOX, TICKED_BOX + "; n/a, none required"))
    ]


def test_dry_run_prints_reviewer_box_change_without_writing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    r = FakeRunner(
        body=BODY_OK + TEMPLATE_BOX + "\n",
        comments=("quant-auditor: PASS\nreviewed at abc1234def",),
    )
    assert ready_pr.ready(r, 69, dry_run=True) == 0
    assert TICKED_BOX + "; quant-auditor: PASS at abc1234d" in capsys.readouterr().out
    assert r.edited_bodies == []


def test_reviewer_box_needs_the_reviewed_sha_to_annotate_pass() -> None:
    r = FakeRunner(body=BODY_OK + TEMPLATE_BOX + "\n", comments=("quant-auditor: PASS",))
    with pytest.raises(ready_pr.ReadyError, match="reviewed at"):
        ready_pr.ready(r, 69, dry_run=True)
    assert r.edited_bodies == []


def test_stale_or_foreign_review_sha_does_not_tick_the_box() -> None:
    body = BODY_OK + TEMPLATE_BOX + "\n"
    comment = ("quant-auditor: PASS\nreviewed at abc1234def",)
    for r in (
        FakeRunner(body=body, comments=comment, review_sha_ancestor=False),
        FakeRunner(
            body=body,
            comments=comment,
            since_review_touched=["src/tradepartner/store/asof.py"],
            own_patch_at_head="+changed",  # the PR's own patch moved since the review
        ),
    ):
        with pytest.raises(ready_pr.ReadyError, match="review no longer covers"):
            ready_pr.ready(r, 69, dry_run=True)
        assert r.edited_bodies == []


def test_review_sha_ancestor_with_only_unrelated_changes_can_tick() -> None:
    body = BODY_OK + TEMPLATE_BOX + "\n"
    r = FakeRunner(
        body=body,
        comments=("quant-auditor: PASS\nreviewed at abc1234def",),
        since_review_touched=["docs/x.md"],
    )
    assert ready_pr.ready(r, 69, wait=False) == 0
    assert r.edited_bodies == [
        (
            69,
            body.replace(TEMPLATE_BOX, TICKED_BOX + "; quant-auditor: PASS at abc1234d"),
        )
    ]


def test_reviewer_box_preserves_crlf_line_endings() -> None:
    body = BODY_OK.replace("\n", "\r\n") + TEMPLATE_BOX + "\r\nNext line\r\n"
    r = FakeRunner(body=body, comments=("quant-auditor: PASS\nreviewed at abc1234def",))
    assert ready_pr.ready(r, 69, wait=False) == 0
    assert r.edited_bodies == [
        (
            69,
            body.replace(
                TEMPLATE_BOX + "\r\n", TICKED_BOX + "; quant-auditor: PASS at abc1234d\r\n"
            ),
        )
    ]


def test_body_changed_during_checks_is_not_overwritten() -> None:
    body = BODY_OK + TEMPLATE_BOX + "\n"
    r = FakeRunner(body=body, comments=("quant-auditor: PASS\nreviewed at abc1234def",))
    original_check = r.run_check

    def check_and_edit(cmd: Sequence[str]) -> bool:
        if r._pr.body == body:
            r._pr = ready_pr.Pr(
                69, "feat/69-x", "main", True, body + "external edit\n", r._pr.comments
            )
        return original_check(cmd)

    r.run_check = check_and_edit
    with pytest.raises(ready_pr.ReadyError, match="PR body changed during checks"):
        ready_pr.ready(r, 69, wait=False)
    assert r.edited_bodies == []


def test_redact_strips_credentials_from_urls() -> None:
    assert ready_pr._redact("fatal: https://x:ghp_abc@github.com/a/b\n") == (
        "fatal: https://***@github.com/a/b"
    )
    assert ready_pr._redact("plain error") == "plain error"


def test_ci_failure_leaves_the_pr_a_draft() -> None:
    # the first answer is the draft's head check before labelling (#1192)
    r = FakeRunner(checks_after=["success", "failure"])
    with pytest.raises(ready_pr.ReadyError, match="CI failure"):
        ready_pr.ready(r, 69, poll_s=0)
    assert r.readied == []
    r = FakeRunner(checks_after=["success", "pending", "pending"])
    with pytest.raises(ready_pr.ReadyError, match="timeout"):
        ready_pr.ready(r, 69, poll_s=0, timeout_s=0)


def test_tests_needed_only_for_code_tests_scripts_and_deps() -> None:
    for code in (
        ["src/tradepartner/store/asof.py"],
        ["tests/test_team.py"],
        ["scripts/ready_pr.py"],
        ["pyproject.toml"],
        ["uv.lock"],
        [".github/workflows/ci.yml"],
        [".github/pull_request_template.md"],
        [".python-version"],
        ["docs/STATUS.md", "src/tradepartner/x.py"],
        # the dashboard's config, mirrored by tests/dashboard/test_health_page.py (#3222)
        [".streamlit/config.toml"],
    ):
        assert ready_pr.tests_needed(code), code
    for docs in (
        [],
        ["docs/plans/phase-2.md", "docs/status.d/78-x.md", "changelog.d/78-x.md"],
        ["CLAUDE.md", ".claude/skills/ready-pr/SKILL.md", "README.md"],
        ["docs/src/notes.md", "srcfile.txt", "pyproject.toml.bak", "sub/uv.lock"],
    ):
        assert not ready_pr.tests_needed(docs), docs


def test_every_dashboard_path_triggers_pytest() -> None:
    """A diff that needs tests/dashboard (ci_tested_tree's scope, #3221) must run pytest at
    all: otherwise a `.streamlit/`-only PR skips every shard and main catches it (#3222)."""
    path = Path(__file__).resolve().parents[1] / "scripts" / "ci_tested_tree.py"
    spec = importlib.util.spec_from_file_location("ci_tested_tree_for_ready_pr", path)
    assert spec is not None and spec.loader is not None
    tree = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tree)
    for prefix in tree.DASHBOARD_TEST_PREFIXES:
        paths = [f"{prefix}config.toml"]
        assert tree.dashboard_tests_needed(paths), prefix
        assert ready_pr.tests_needed(paths), prefix


BUDGET = "tests/test_docs_budget.py"
STATIC_CHECK = ready_pr.STATIC_INVARIANT_CHECK


def _ran_pytest(r: FakeRunner) -> bool:
    return any("pytest" in c for c in r.checks_run)


def _ran_suite(r: FakeRunner) -> bool:
    """pytest beyond the always-run docs-budget check."""
    return any("pytest" in c and c[-1] != BUDGET and c != STATIC_CHECK for c in r.checks_run)


def test_pytest_runs_locally_only_when_needed_unless_forced_or_skipped() -> None:
    docs_only = ["docs/plans/p.md", "docs/status.d/69-x.md", "changelog.d/69-x.md"]
    code = FakeRunner()
    assert ready_pr.ready(code, 69, dry_run=True) == 0
    assert not _ran_suite(code)  # CI runs the full suite on a code diff (#1130)
    assert [c[-1] for c in code.checks_run] == [".", ".", "mypy", "check", BUDGET, STATIC_CHECK[-1]]

    code_forced = FakeRunner()
    assert ready_pr.ready(code_forced, 69, dry_run=True, run_tests=True) == 0
    assert [c[-1] for c in code_forced.checks_run] == [
        ".",
        ".",
        "mypy",
        "check",
        BUDGET,
        STATIC_CHECK[-1],
        "-q",
    ]

    docs = FakeRunner(touched=docs_only, comments=())
    assert ready_pr.ready(docs, 69, dry_run=True) == 0
    assert not _ran_suite(docs)
    assert [c[-1] for c in docs.checks_run] == [".", ".", "mypy", "check", BUDGET, STATIC_CHECK[-1]]

    forced = FakeRunner(touched=docs_only, comments=())
    assert ready_pr.ready(forced, 69, dry_run=True, run_tests=True) == 0
    assert _ran_pytest(forced)

    skipped = FakeRunner()
    assert ready_pr.ready(skipped, 69, dry_run=True, run_tests=False) == 0
    assert not _ran_suite(skipped)


def test_pytest_decision_is_printed(capsys: pytest.CaptureFixture[str]) -> None:
    ready_pr.ready(
        FakeRunner(touched=["docs/a.md", "docs/status.d/69-x.md", "changelog.d/69-x.md"]),
        69,
        dry_run=True,
    )
    assert "skipping local pytest" in capsys.readouterr().out
    ready_pr.ready(FakeRunner(), 69, dry_run=True)
    assert "CI runs this diff's tests" in capsys.readouterr().out
    ready_pr.ready(FakeRunner(), 69, dry_run=True, run_tests=False)
    assert "--no-tests" in capsys.readouterr().out


def test_cli_tests_flags_are_exclusive() -> None:
    p = ready_pr.build_parser()
    assert p.parse_args(["5"]).tests is None
    assert p.parse_args(["5", "--tests"]).tests is True
    assert p.parse_args(["5", "--no-tests"]).tests is False
    with pytest.raises(SystemExit):
        p.parse_args(["5", "--tests", "--no-tests"])
    assert p.parse_args(["5"]).full_tests is False
    assert p.parse_args(["5", "--full-tests"]).full_tests is True
    for other in ("--tests", "--no-tests"):
        with pytest.raises(SystemExit):
            p.parse_args(["5", "--full-tests", other])


def test_cli_tests_needed_reads_paths_from_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CI pipes `git diff --name-only` in and gates its Tests step on the answer."""
    import io

    for stdin, answer in (
        ("docs/plans/phase-2.md\nchangelog.d/78-x.md\n", "no"),
        ("docs/STATUS.md\nsrc/tradepartner/x.py\n", "yes"),
        ("", "no"),
    ):
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        assert ready_pr.main(["--tests-needed"]) == 0
        assert capsys.readouterr().out.strip() == answer, stdin


def test_cli_needs_a_pr_unless_tests_needed() -> None:
    with pytest.raises(SystemExit):
        ready_pr.main([])


def test_touched_paths_list_both_sides_of_a_rename() -> None:
    """A file moved out of `src/` must still count as touching `src/`: git's default
    rename detection would list only the new path. Non-ASCII paths come unquoted."""
    r = FakeRunner()
    ready_pr.ready(r, 69, dry_run=True)
    diffs = [c for c in r.calls if "diff" in c and "--diff-filter=U" not in c]
    touched = [c for c in diffs if "--diff-filter=D" not in c]
    assert touched, r.calls
    for call in touched:
        assert "--no-renames" in call, call
        assert "-z" in call, call


def test_lacks_changelog_bullets_only_matters_on_feat_and_fix() -> None:
    status_only = "- #69 done (PR #70)\n"
    full = "- #69 done\n### Fixed\n- f (#69)\n"
    assert ready_pr.lacks_changelog_bullets("feat/69-x", [status_only])
    assert ready_pr.lacks_changelog_bullets("fix/69-x", [])
    assert ready_pr.lacks_changelog_bullets("fix/69-x", ["### Added\n"])
    assert not ready_pr.lacks_changelog_bullets("fix/69-x", [full])
    assert not ready_pr.lacks_changelog_bullets("docs/69-x", [status_only])


def test_a_feat_pr_with_a_status_only_fragment_is_not_ready() -> None:
    r = FakeRunner(
        touched=["src/tradepartner/x.py", "changelog.d/69-x.md"],
        conflicted={"changelog.d/69-x.md": "- #69 done (PR #70)\n"},
    )
    with pytest.raises(ready_pr.ReadyError, match="records its change in CHANGELOG"):
        ready_pr.ready(r, 69, dry_run=True)
    legacy_only = FakeRunner(touched=["src/tradepartner/x.py", "docs/status.d/69-x.md"])
    with pytest.raises(ready_pr.ReadyError, match="records its change in CHANGELOG"):
        ready_pr.ready(legacy_only, 69, dry_run=True)


# ── plan ticks after merge (#2280) ──────────────────────────────────────────────

PLAN_MAIN = "## Tasks\n- [x] **T1: Old.** · Files: `a.py`\n- [ ] **T2: Mine.** · Files: `b.py`\n"
PLAN_TICKED = PLAN_MAIN.replace(
    "- [ ] **T2: Mine.** · Files: `b.py`", "- [x] **T2: Mine.** (#69, PR #69)"
)


def test_plan_ticks_lists_lines_open_on_main_and_ticked_on_the_branch() -> None:
    assert ready_pr.plan_ticks(PLAN_MAIN, PLAN_TICKED) == ["T2"]
    added = PLAN_MAIN + "- [ ] **T3: New.** · Files: `c.py`\n"
    assert ready_pr.plan_ticks(PLAN_MAIN, added) == []  # an amendment adding a line ticks nothing
    assert ready_pr.plan_ticks(PLAN_MAIN, PLAN_MAIN.replace("Old", "Older")) == []


def test_fragment_tasks_reads_task_lines_with_the_fragments_shape() -> None:
    texts = ["task: T2 (PR #69)\n- s\n### Added\n- a\n", "### Fixed\n- f\n", "task: T3\n"]
    assert ready_pr.fragment_tasks(texts) == {"T2": 69}
    spec = importlib.util.spec_from_file_location(
        "fragments_for_ready", Path(__file__).resolve().parents[1] / "scripts" / "fragments.py"
    )
    assert spec is not None and spec.loader is not None
    fragments = importlib.util.module_from_spec(spec)
    sys.modules["fragments_for_ready"] = fragments
    spec.loader.exec_module(fragments)
    assert ready_pr.FRAGMENT_TASK_RE.pattern == fragments.TASK_LINE_RE.pattern


def test_a_pr_that_ticks_a_plan_box_is_refused_unless_it_is_a_fold() -> None:
    plan = "docs/plans/x.md"
    ticks = FakeRunner(
        touched=["src/tradepartner/store/asof.py", plan, "changelog.d/69-x.md"],
        main_files={plan: PLAN_MAIN},
        conflicted={plan: PLAN_TICKED},
    )
    with pytest.raises(ready_pr.ReadyError, match=r"ticks plan lines.*T2.*--task T2"):
        ready_pr.ready(ticks, 69, dry_run=True)
    fold = FakeRunner(
        touched=["docs/STATUS.md", plan, "changelog.d/1-a.md", "changelog.d/69-x.md"],
        deleted=["changelog.d/1-a.md"],
        main_files={plan: PLAN_MAIN, "docs/STATUS.md": "## Recently done\n"},
        conflicted={plan: PLAN_TICKED, "docs/STATUS.md": "## Recently done\n- f\n"},
    )
    assert ready_pr.ready(fold, 69, dry_run=True) == 0
    amendment = FakeRunner(
        touched=[plan, "changelog.d/69-x.md"],
        main_files={plan: PLAN_MAIN},
        conflicted={plan: PLAN_MAIN + "- [ ] **T3: New.** · Files: `c.py`\n"},
    )
    assert ready_pr.ready(amendment, 69, dry_run=True) == 0


def test_a_plan_task_pr_names_its_task_and_pr_in_its_fragment() -> None:
    frag = "changelog.d/69-x.md"
    touched = ["src/tradepartner/store/asof.py", frag]
    missing = FakeRunner(touched=touched, issue_labels=("task:T2", "team:atlas"))
    with pytest.raises(ready_pr.ReadyError, match=r"`task: T2 \(PR #69\)`"):
        ready_pr.ready(missing, 69, dry_run=True)
    wrong_pr = FakeRunner(
        touched=touched,
        issue_labels=("task:T2",),
        conflicted={frag: "task: T2 (PR #70)\n### Added\n- x (#69)\n"},
    )
    with pytest.raises(ready_pr.ReadyError, match=r"may not add.*task: T2 \(PR #70\)"):
        ready_pr.ready(wrong_pr, 69, dry_run=True)
    named = FakeRunner(
        touched=touched,
        issue_labels=("task:T2",),
        conflicted={frag: "task: T2 (PR #69)\n### Added\n- x (#69)\n"},
    )
    assert ready_pr.ready(named, 69, dry_run=True) == 0
    # An issue that is not a plan task (size S) needs no task line.
    assert ready_pr.ready(FakeRunner(touched=touched), 69, dry_run=True) == 0


def test_stray_task_lines_only_this_issue_this_pr_and_its_labels() -> None:
    texts = {
        "changelog.d/69-x.md": "task: T2 (PR #69)\ntask: T3 (PR #69)\ntask: T2 (PR #70)\n",
        "changelog.d/12-other.md": "task: T2 (PR #69)\n- s\n",
        "changelog.d/69-y.md": "- no task line\n",
    }
    assert ready_pr.stray_task_lines(69, 69, ["T2"], texts) == [
        "changelog.d/12-other.md: task: T2 (PR #69)",
        "changelog.d/69-x.md: task: T3 (PR #69)",
        "changelog.d/69-x.md: task: T2 (PR #70)",
    ]
    # No task label (a size-S issue) or no issue: every task line is stray.
    assert len(ready_pr.stray_task_lines(69, 69, [], texts)) == 4
    assert len(ready_pr.stray_task_lines(None, 69, ["T2"], texts)) == 4


def test_a_task_line_for_an_unlabelled_issue_stops_even_with_allow_shared_files() -> None:
    frag = "changelog.d/69-x.md"
    r = FakeRunner(
        touched=["src/tradepartner/store/asof.py", frag],
        conflicted={frag: "task: T2 (PR #69)\n### Added\n- x (#69)\n"},
    )
    with pytest.raises(ready_pr.ReadyError, match="may not add"):
        ready_pr.ready(r, 69, dry_run=True, allow_shared_files=True)


# ── targeted local tests (#456) ─────────────────────────────────────────────────

SOURCES = {
    "tests/store/test_asof.py": "from tradepartner.store.asof import as_of\n",
    "tests/lookahead/test_la.py": "from tradepartner.store import (\n    db,\n    asof,\n)\n",
    "tests/store/test_journal.py": "from tradepartner.store.journal import fills_for\n",
    "tests/store/test_other.py": "import tradepartner.store.asof_extra\n",
    "tests/test_config.py": "from tradepartner.config import Settings\n",
    "tests/test_ready_pr.py": 'SPEC = ROOT / "scripts" / "ready_pr.py"\n',
    "tests/test_docs_budget.py": "from tradepartner.config import Settings\n",
    "tests/execution/test_boundaries.py": "SRC = ROOT / 'src'\n",
    "tests/execution/test_sdk_boundary.py": "SRC = ROOT / 'src'\n",
    "tests/test_no_literals.py": "SRC = ROOT / 'src'\n",
    "tests/test_no_forbidden_imports.py": "SRC = ROOT / 'src'\n",
    "tests/backtest/test_store_provider.py": "from tradepartner.backtest import store_provider\n",
    "tests/backtest/test_costs.py": "from tradepartner.backtest.costs import cost\n",
    "tests/test_ci_workflow.py": 'CI = ROOT / ".github" / "workflows" / "ci.yml"\n',
    "tests/picks/test_score.py": "from tradepartner.picks.score import score\n",
    "tests/backtest/test_engine.py": "from tradepartner.backtest.engine import run\n",
    "tests/dashboard/test_desk.py": "from tradepartner.dashboard.desk import page\n",
}
SRC_WIDE = (
    "tests/execution/test_boundaries.py",
    "tests/execution/test_sdk_boundary.py",
    "tests/test_no_forbidden_imports.py",
    "tests/test_no_literals.py",
)


def test_a_changed_module_runs_the_tests_that_import_it_and_the_tree_scans() -> None:
    got = ready_pr.targeted_tests(["src/tradepartner/picks/score.py"], SOURCES)
    assert got == tuple(sorted({"tests/picks/test_score.py", *SRC_WIDE}))
    # a picks/ change selects picks tests and not backtest tests (#3795)
    assert "tests/backtest/test_costs.py" not in got


def test_a_module_reaches_the_tests_of_the_modules_that_import_it() -> None:
    """#3795: a test that imports only `picks.pack` still runs when `picks.score`, which
    `pack` imports (through a chain), changes."""
    src = {
        "src/tradepartner/picks/pack.py": "from tradepartner.picks import score\n",
        "src/tradepartner/picks/cmd.py": "import tradepartner.picks.pack\n",
        "src/tradepartner/picks/score.py": "X = 1\n",
    }
    tests = {
        **SOURCES,
        "tests/picks/test_cmd.py": "from tradepartner.picks.cmd import run\n",
    }
    got = ready_pr.targeted_tests(["src/tradepartner/picks/score.py"], tests, (), src)
    assert got is not None and "tests/picks/test_cmd.py" in got
    assert "tests/picks/test_cmd.py" not in (
        ready_pr.targeted_tests(["src/tradepartner/picks/score.py"], tests) or ()
    )


@pytest.mark.parametrize(
    "path",
    [
        "src/tradepartner/config.py",
        "src/tradepartner/config_data.py",
        "src/tradepartner/store/schema.py",
        "src/tradepartner/store/asof.py",
        "src/tradepartner/execution/plan.py",
        "src/tradepartner/adapters/alpaca_broker.py",
        "src/tradepartner/adapters/broker.py",
        "src/tradepartner/adapters/fake_broker.py",
        "src/tradepartner/picks/guard_cmd.py",
        "src/tradepartner/picks/commands.py",
        "src/tradepartner/dashboard/book_actions.py",
        "tests/conftest.py",
        "tests/store/conftest.py",
        "tests/fixtures/alpaca/orders.json",
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/ci.yml",
    ],
)
def test_a_core_path_selects_the_full_suite(path: str) -> None:
    assert ready_pr.is_core_path(path)
    assert ready_pr.targeted_tests([path], SOURCES) is None
    assert ready_pr.ci_scope([path, "src/tradepartner/picks/score.py"], SOURCES) == ("full", ())


def test_ci_scope_none_files_or_full() -> None:
    assert ready_pr.ci_scope(["docs/a.md", "changelog.d/1-x.md"], SOURCES) == ("none", ())
    # a picks/ change: the picks tests, the static checks and the docs budget; no backtest test
    kind, files = ready_pr.ci_scope(["src/tradepartner/picks/score.py"], SOURCES)
    assert kind == "files"
    assert "tests/picks/test_score.py" in files
    assert ready_pr.DOCS_BUDGET_TEST in files
    assert set(ready_pr.STATIC_INVARIANT_TESTS) <= set(files)
    assert "tests/backtest/test_costs.py" not in files
    # a changed test file selects itself
    kind, files = ready_pr.ci_scope(["tests/store/test_journal.py"], SOURCES)
    assert kind == "files" and "tests/store/test_journal.py" in files
    # a module no test names cannot be told: the full suite
    assert ready_pr.ci_scope(["src/tradepartner/picks/orphan.py"], SOURCES) == ("full", ())


def test_a_wide_mapping_runs_the_full_suite_and_shards_follow_the_file_count() -> None:
    many = {
        f"tests/picks/test_f{i}.py": "from tradepartner.picks.score import s\n" for i in range(300)
    }
    assert ready_pr.ci_scope(["src/tradepartner/picks/score.py"], many) == ("full", ())
    assert ready_pr.targeted_shards(["tests/a.py"]) == 1
    assert ready_pr.targeted_shards([f"tests/t{i}.py" for i in range(8)]) == 1
    assert ready_pr.targeted_shards([f"tests/t{i}.py" for i in range(9)]) == 2
    assert ready_pr.targeted_shards([f"tests/t{i}.py" for i in range(200)]) == 10
    # a node id counts as its file
    assert ready_pr.targeted_shards(["tests/a.py", "tests/a.py::test_x"]) == 1
    assert ready_pr.matrix_base("pytest-targeted (3)") == "pytest-targeted"


def test_the_cli_ci_scope_prints_the_choice(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    for stdin, first in (
        ("docs/a.md\n", "none"),
        ("src/tradepartner/config.py\n", "full"),
        ("tests/test_ci_workflow.py\n", "files 1"),
    ):
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        assert ready_pr.main(["--ci-scope"]) == 0
        out = capsys.readouterr().out.splitlines()
        assert out[0] == first, (stdin, out[:3])
        if first.startswith("files"):
            assert "tests/test_ci_workflow.py" in out


def test_changed_tests_and_scripts_run_themselves_or_their_tests() -> None:
    assert ready_pr.targeted_tests(["tests/store/test_journal.py"], SOURCES) == (
        "tests/store/test_journal.py",
    )
    assert ready_pr.targeted_tests(["scripts/ready_pr.py"], SOURCES) == ("tests/test_ready_pr.py",)
    # a deleted or renamed-away test file (not tracked any more) is not run
    assert ready_pr.targeted_tests(
        ["tests/store/test_gone.py", "tests/store/test_journal.py"], SOURCES
    ) == ("tests/store/test_journal.py",)
    # a .github file outside workflows/ runs the tests that read it; one no test names maps
    # to nothing. A workflow is a core path: the full suite (#3795).
    assert ready_pr.targeted_tests([".github/ISSUE_TEMPLATE/bug.yml"], SOURCES) == ()
    assert ready_pr.targeted_tests([".github/workflows/ci.yml"], SOURCES) is None


def test_paths_no_test_can_fail_map_to_nothing() -> None:
    for paths in (["docs/plans/p.md", "changelog.d/69-x.md"], [".github/rulesets/main.json"]):
        assert ready_pr.targeted_tests(paths, SOURCES) == (), paths


@pytest.mark.parametrize(
    "path",
    [
        "tests/conftest.py",
        "tests/execution/conftest.py",
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        "tests/fixtures/alpaca/orders.json",
        "tests/helpers.py",
        "src/tradepartner/store/__init__.py",
        "src/tradepartner/py.typed",
        "src/tradepartner/backtest/gone.py",  # no test names it: the mapping is unclear
        "scripts/no_tests_name_me.py",
    ],
)
def test_unclear_mappings_fall_back_to_the_full_suite(path: str) -> None:
    assert ready_pr.targeted_tests([path, "scripts/ready_pr.py"], SOURCES) is None


def test_a_backtest_module_also_runs_the_backtest_subtree_scan() -> None:
    assert ready_pr.targeted_tests(["src/tradepartner/backtest/costs.py"], SOURCES) == tuple(
        sorted({"tests/backtest/test_costs.py", "tests/backtest/test_store_provider.py", *SRC_WIDE})
    )


def test_a_deleted_module_falls_back_to_the_full_suite() -> None:
    gone = "src/tradepartner/store/asof.py"
    assert ready_pr.targeted_tests([gone], SOURCES, deleted=[gone]) is None


def test_tests_runs_only_the_mapped_tests_unless_full_tests(
    capsys: pytest.CaptureFixture[str],
) -> None:
    targeted = FakeRunner(
        test_sources=SOURCES,
        touched=["src/tradepartner/picks/score.py", "changelog.d/69-x.md"],
        comments=(
            "quant-auditor: PASS\nreviewed at abc1234def",
            "safety-reviewer: PASS\nreviewed at abc1234def",
        ),
    )
    assert ready_pr.ready(targeted, 69, dry_run=True, run_tests=True) == 0
    assert targeted.checks_run[-1] == (
        *ready_pr.PYTEST_CHECK,
        *sorted({"tests/picks/test_score.py", *SRC_WIDE}),
    )
    assert "targeted" in capsys.readouterr().out

    full = FakeRunner(
        test_sources=SOURCES,
        comments=(
            "quant-auditor: PASS\nreviewed at abc1234def",
            "safety-reviewer: PASS\nreviewed at abc1234def",
        ),
    )
    assert ready_pr.ready(full, 69, dry_run=True, full_tests=True) == 0
    assert full.checks_run[-1] == ready_pr.PYTEST_CHECK
    assert "--full-tests" in capsys.readouterr().out

    unclear = FakeRunner(test_sources=SOURCES, touched=["uv.lock", "changelog.d/69-x.md"])
    unclear._pr = ready_pr.Pr(
        69, "feat/69-x", "main", True, BODY_OK, ("safety-reviewer: PASS\nreviewed at abc1234def",)
    )
    assert ready_pr.ready(unclear, 69, dry_run=True, run_tests=True) == 0
    assert unclear.checks_run[-1] == ready_pr.PYTEST_CHECK

    ci_only = FakeRunner(touched=[".github/ISSUE_TEMPLATE/bug.yml", "changelog.d/69-x.md"])
    ci_only._pr = ready_pr.Pr(
        69, "feat/69-x", "main", True, BODY_OK, ("safety-reviewer: PASS\nreviewed at abc1234def",)
    )
    assert ready_pr.ready(ci_only, 69, dry_run=True) == 0
    assert not _ran_suite(ci_only)
    assert "CI runs this diff's tests" in capsys.readouterr().out


def test_a_moved_module_counts_as_deleted_at_its_old_path() -> None:
    moved = FakeRunner(
        test_sources=SOURCES,
        touched=[
            "src/tradepartner/store/asof.py",
            "src/tradepartner/store/asof2.py",
            "changelog.d/69-x.md",
        ],
        deleted=["src/tradepartner/store/asof.py"],
    )
    assert ready_pr.ready(moved, 69, dry_run=True, run_tests=True) == 0
    assert moved.checks_run[-1] == ready_pr.PYTEST_CHECK
    assert (
        "git",
        "diff",
        "--no-renames",
        "--name-only",
        "--diff-filter=D",
        "origin/main...HEAD",
    ) in moved.calls


def test_full_suite_runs_in_parallel_only_with_xdist() -> None:
    """#581: `-n auto` is added to the bare full-suite command, never to a targeted run."""
    full = ready_pr.PYTEST_CHECK
    assert ready_pr.parallel_if_full_suite(full, xdist=True) == (*full, "-n", "auto")
    assert ready_pr.parallel_if_full_suite(full, xdist=False) == full
    targeted = (*full, "tests/test_cli.py")
    assert ready_pr.parallel_if_full_suite(targeted, xdist=True) == targeted
    other = ("uv", "run", "mypy")
    assert ready_pr.parallel_if_full_suite(other, xdist=True) == other


def test_ci_timeout_default_is_45_minutes() -> None:
    assert ready_pr.CI_TIMEOUT_S == 45 * 60
    assert ready_pr.build_parser().parse_args(["1"]).timeout_min == 45


def test_pytest_env_sets_a_per_checkout_basetemp_when_none_given(tmp_path: Path) -> None:
    out = ready_pr.pytest_env({"PATH": "/bin"}, tmp_path)
    assert out["PYTEST_ADDOPTS"] == f"--basetemp={tmp_path / '.pytest-tmp'}"
    assert out["PATH"] == "/bin"
    out = ready_pr.pytest_env({"PYTEST_ADDOPTS": "-x"}, tmp_path)
    assert out["PYTEST_ADDOPTS"] == f"-x --basetemp={tmp_path / '.pytest-tmp'}"


def test_pytest_env_quotes_a_path_with_spaces(tmp_path: Path) -> None:
    import shlex

    root = tmp_path / "My Projects"
    opts = ready_pr.pytest_env({}, root)["PYTEST_ADDOPTS"]
    assert shlex.split(opts) == [f"--basetemp={root / '.pytest-tmp'}"]


def test_pytest_env_keeps_the_callers_basetemp(tmp_path: Path) -> None:
    env = {"PYTEST_ADDOPTS": "--basetemp=/scratch/pytest -q"}
    assert ready_pr.pytest_env(env, tmp_path) == env


def test_the_new_template_has_no_box_ready_pr_cannot_tick() -> None:
    body = (Path(__file__).parent.parent / ".github" / "pull_request_template.md").read_text()
    boxes = ready_pr.unchecked_boxes(body)
    assert len(boxes) == 4
    assert not any("uv run pytest" in b for b in boxes)
    assert ready_pr.unchecked_boxes(body.replace("- [ ]", "- [x]")) == []


def test_static_invariant_tests_run_on_every_run_with_two_workers() -> None:
    """The whole-tree static tests run locally even when local pytest is skipped (#2367)."""
    names = ready_pr.STATIC_INVARIANT_TESTS
    for needle in (
        "test_boundaries.py",
        "test_accept_rejections_boundary.py",
        "test_no_literals.py",
        "test_no_forbidden_imports.py",
        "test_marks.py::test_module_has_no_write_statements",
        "test_app.py::test_dashboard_modules_never_open_a_store_connection_or_write",
        "test_missing_candidate_bar.py::test_reason_and_alert_kind_are_declared",
    ):
        assert any(n.endswith(needle) for n in names), needle
    assert ("uv", "run", "pytest", "-q", "-n", "2", *names) == ready_pr.STATIC_INVARIANT_CHECK
    for kwargs in ({}, {"run_tests": False}, {"run_tests": True}):
        r = FakeRunner()
        assert ready_pr.ready(r, 69, dry_run=True, **kwargs) == 0  # type: ignore[arg-type]
        assert r.checks_run.count(ready_pr.STATIC_INVARIANT_CHECK) == 1
    docs = FakeRunner(touched=["docs/a.md", "changelog.d/69-x.md"])
    assert ready_pr.ready(docs, 69, dry_run=True) == 0
    assert ready_pr.STATIC_INVARIANT_CHECK in docs.checks_run


def test_a_failing_static_test_stops_before_the_push() -> None:
    r = FakeRunner()
    r.run_check = lambda cmd: tuple(cmd) != ready_pr.STATIC_INVARIANT_CHECK  # type: ignore[method-assign]
    with pytest.raises(ready_pr.ReadyError, match="static invariant tests failed"):
        ready_pr.ready(r, 69)
    assert r.pushed == []


def test_every_static_invariant_test_file_exists() -> None:
    """A renamed test file would silently drop out of the static check (#2387)."""
    root = Path(__file__).resolve().parents[1]
    for entry in ready_pr.STATIC_INVARIANT_TESTS:
        assert (root / entry.split("::")[0]).is_file(), entry


def test_book_page_requires_the_safety_review() -> None:
    path = "src/tradepartner/dashboard/book_page.py"
    assert ready_pr.required_reviews([path]) == {"safety-reviewer"}


# ── #3147: the exam ledger's append-only check ─────────────────────────────────────

LEDGER = ready_pr.EXAM_LEDGER
LEDGER_MAIN = 'budget = 4\nbudget_adr = "docs/decisions/0016.md#a"\n'
LEDGER_ENTRY = """
[[exam]]
seq = 1
hypothesis = "h"
hypothesis_fingerprint = "f"
family = "fam"
book_id = "b"
window_id = {window_id}
start_date = 2027-01-04
kill_line = "https://github.com/o/r/issues/1#issuecomment-2"
campaign_k = -1
outcome = "{outcome}"
outcome_on = 2027-01-04
"""


def _ledger_runner(branch_text: str | None, main_text: str | None = LEDGER_MAIN) -> FakeRunner:
    return FakeRunner(
        touched=[LEDGER, "changelog.d/69-x.md"],
        deleted=[LEDGER] if branch_text is None else [],
        main_files={} if main_text is None else {LEDGER: main_text},
        conflicted={} if branch_text is None else {LEDGER: branch_text},
        comments=(),
    )


def test_an_appended_pending_exam_entry_passes_the_ledger_check(
    capsys: pytest.CaptureFixture[str],
) -> None:
    branch = LEDGER_MAIN + LEDGER_ENTRY.format(outcome="pending", window_id=0)
    assert ready_pr.ready(_ledger_runner(branch), 69, dry_run=True) == 0
    assert "class B" in capsys.readouterr().out


@pytest.mark.parametrize("allow_shared_files", [False, True])
def test_a_ledger_change_that_is_not_append_only_is_refused(allow_shared_files: bool) -> None:
    main = LEDGER_MAIN + LEDGER_ENTRY.format(outcome="pending", window_id=0)
    with pytest.raises(ready_pr.ReadyError, match=r"exam_ledger_not_append_only.*removed"):
        ready_pr.ready(
            _ledger_runner(LEDGER_MAIN, main),
            69,
            dry_run=True,
            allow_shared_files=allow_shared_files,
        )


def test_an_entry_appended_as_passed_is_refused() -> None:
    branch = LEDGER_MAIN + LEDGER_ENTRY.format(outcome="passed", window_id=7)
    with pytest.raises(
        ready_pr.ReadyError, match=r"exam_ledger_not_append_only.*appended as passed"
    ):
        ready_pr.ready(_ledger_runner(branch), 69, dry_run=True)


def test_a_budget_raise_without_budget_adr_is_refused() -> None:
    with pytest.raises(ready_pr.ReadyError, match="budget changed 4 -> 5 without budget_adr"):
        ready_pr.ready(_ledger_runner(LEDGER_MAIN.replace("4", "5")), 69, dry_run=True)


def test_a_budget_or_budget_adr_change_is_named_for_the_owner(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#3147 comment: `check_append_only` lets `budget` move with any new `budget_adr`,
    so the run names the change; the class-B rule (the owner's word) is what lands it."""
    branch = LEDGER_MAIN.replace("4", "5").replace("#a", "#b")
    assert ready_pr.ready(_ledger_runner(branch), 69, dry_run=True) == 0
    out = capsys.readouterr().out
    assert "budget 4 -> 5" in out and "budget_adr" in out


def test_an_invalid_or_deleted_ledger_is_refused() -> None:
    with pytest.raises(ready_pr.ReadyError, match="exam_ledger_invalid"):
        ready_pr.ready(_ledger_runner("budget = 4\n"), 69, dry_run=True)
    with pytest.raises(ready_pr.ReadyError, match="deletes"):
        ready_pr.ready(_ledger_runner(None), 69, dry_run=True)


def test_a_new_ledger_is_loaded_and_checked_as_appended_to_nothing() -> None:
    assert ready_pr.exam_ledger_refusal(None, LEDGER_MAIN) is None
    passed = LEDGER_MAIN + LEDGER_ENTRY.format(outcome="passed", window_id=7)
    assert "appended as passed" in (ready_pr.exam_ledger_refusal(None, passed) or "")


def test_an_already_ticked_box_is_rechecked_against_the_head() -> None:
    """#3318: a src commit after a PASS and a ticked box still needs a fresh review."""
    r = FakeRunner(
        body=BODY_OK + TICKED_BOX + "\n",
        comments=("quant-auditor: PASS\nreviewed at abc1234def",),
        since_review_touched=["src/tradepartner/store/asof.py"],
        own_patch_at_review="+a",
        own_patch_at_head="+a\n+new",
    )
    with pytest.raises(ready_pr.ReadyError, match="review no longer covers"):
        ready_pr.ready(r, 69, dry_run=True)


def test_review_covers_head_real_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#3318 on real git: an own src commit stales a review, a main-only merge does not."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(path: str, text: str, msg: str) -> None:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
        git("add", path)
        git("commit", "-m", msg)

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("commit", "--allow-empty", "-m", "base")
    git("switch", "-c", "feature")
    own = "src/tradepartner/store/asof.py"
    commit(own, "one\n", "own")
    reviewed = git("rev-parse", "HEAD")
    runner = ready_pr.ShellRunner(tmp_path)
    touched = [own]
    required = {"quant-auditor"}
    shas = {"quant-auditor": reviewed}
    assert ready_pr.review_covers_head(runner, "main", required, shas, touched) == []
    git("switch", "main")
    commit("other.txt", "x\n", "main moves")
    git("switch", "feature")
    git("merge", "--no-edit", "main")
    assert ready_pr.review_covers_head(runner, "main", required, shas, touched) == []
    commit(own, "two\n", "own again")
    assert ready_pr.review_covers_head(runner, "main", required, shas, touched) == ["quant-auditor"]
    assert ready_pr.review_covers_head(runner, "main", required, {}, touched) == ["quant-auditor"]
