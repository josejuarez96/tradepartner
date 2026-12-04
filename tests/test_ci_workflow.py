"""CI workflow guards (#198, #1222): a main run in progress always completes."""

from __future__ import annotations

import itertools
import os
import platform
import random
import re
import shutil
import string
import subprocess
import urllib.request
from pathlib import Path

import pytest

CI = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def _concurrency_block() -> dict[str, str]:
    """Top-level `concurrency:` keys as raw strings (plain text; no YAML dependency)."""
    lines = CI.read_text().splitlines()
    start = lines.index("concurrency:")
    block: dict[str, str] = {}
    for line in lines[start + 1 :]:
        m = re.match(r"^  (\S[^:]*):\s*(.*)$", line)
        if not m:
            break
        block[m.group(1)] = m.group(2).strip()
    return block


TRAIN = "startsWith(github.ref, 'refs/heads/train/')"
NOISE = (
    "(github.event.action == 'labeled' && github.event.label.name != 'ci:full' "
    "&& github.event.label.name != 'ci:run')"
)
MAIN_SHARED = (
    "ci-${{ "
    + NOISE
    + " && format('noise-{0}', github.run_id) || (github.ref == 'refs/heads/main' && 'main' || ("
    + TRAIN
    + " && github.sha || github.ref)) }}"
)


def test_main_runs_in_progress_are_never_cancelled() -> None:
    """On 2026-09-25 each push to main cancelled the run before it, so two broken merges
    went unseen (#189, #193). Main never cancels a run in progress, so every main run that
    starts completes and a red main is always seen. Since #1222 main pushes share one
    group: a group keeps one running and one pending run, so of the commits that land
    while a run is in progress only the newest runs next (it tests the cumulative tree)."""
    block = _concurrency_block()
    assert block["group"] == MAIN_SHARED, block
    assert block["cancel-in-progress"] == (
        "${{ github.ref != 'refs/heads/main' && !" + TRAIN + " && !" + NOISE + " }}"
    ), block


def test_a_label_event_other_than_ci_full_has_its_own_group_and_never_cancels() -> None:
    """#1753: a label other than `ci:run`/`ci:full` starts a run of skipped jobs; it must sit
    in a group of its own (its run id) and not cancel, so it never cancels the head's real run."""
    block = _concurrency_block()
    assert "format('noise-{0}', github.run_id)" in block["group"], block
    assert "!" + NOISE in block["cancel-in-progress"], block


def test_pr_branches_still_cancel_superseded_runs() -> None:
    """Off main the group falls back to the ref, and a new push cancels the old run."""
    block = _concurrency_block()
    assert "|| github.ref)) }}" in block["group"], block
    assert "github.ref != 'refs/heads/main'" in block["cancel-in-progress"], block


def test_train_branches_run_on_push_per_commit_and_are_never_cancelled() -> None:
    """Merge-train spec req 4 (T73): a `train/**` push runs the full suite, in a group of
    its own commit, so a probe pushed during the batch run cancels nothing."""
    text = CI.read_text()
    assert "    branches: [main, 'train/**']" in text
    block = _concurrency_block()
    assert TRAIN in block["group"] and "&& github.sha" in block["group"], block
    assert "!" + TRAIN in block["cancel-in-progress"], block


def test_the_checks_job_token_is_read_only() -> None:
    """T73: every job that can run a train batch's code on a push event (`checks-fast`,
    `pytest-shard`, and the `checks` aggregator — #1112 split the old single `checks`
    job into these) only reads; the `claims` job stays PR-only.

    Sliced from `checks-fast` (not `checks`): with the #1112 split, the literal
    substring `"  checks:\n"` matches the thin aggregator job first, which has no
    checkout step and runs no repository code — asserting read-only permissions on it
    alone would miss a `write` added to `checks-fast` or `pytest-shard`, the jobs that
    actually execute the diff (code-review finding on PR #1113)."""
    text = CI.read_text()
    jobs = text[text.index("  checks-fast:\n") : text.index("  claims:\n")]
    assert jobs.count("    permissions:\n      contents: read\n") >= 3  # fast, shard, checks
    assert "write" not in jobs
    claims = text[text.index("  claims:\n") :]
    assert "if: github.event_name == 'pull_request'" in claims


def test_tests_run_in_parallel_inside_each_shard() -> None:
    """#2056: CI shards use xdist worksteal and skip the redundant count pass."""
    shard = _job("pytest-shard", "checks")
    assert "uv run pytest -n auto --dist worksteal --durations=0 --durations-min=1.0" in shard
    assert "Collected count (this shard)" not in shard
    assert "--collect-only" not in shard


def test_checks_is_a_thin_aggregator_over_fast_and_shards() -> None:
    """#1112: pytest moved into a `pytest-shard` matrix for wall-clock, but the required
    check name every piece of merge tooling reads literally (the `protect-main` ruleset,
    `ready_pr.checks_state`, `merge_train._REQUIRED_CHECKS`) must stay exactly `checks`, so
    a final job by that name needs both the fast job and the shard matrix."""
    text = CI.read_text()
    assert "\n  checks-fast:\n" in text
    assert "\n  pytest-shard:\n" in text
    assert "\n  checks:\n" in text
    checks = text[text.index("\n  checks:\n") :].split("\n  claims:\n", 1)[0]
    lines = [ln.strip() for ln in checks.splitlines()]
    assert "needs: [scope, checks-fast, pytest-shard]" in lines, lines
    assert "if: always()" in checks


def _job(name: str, nxt: str) -> str:
    text = CI.read_text()
    return text[text.index(f"\n  {name}:\n") : text.index(f"\n  {nxt}:\n")]


DRAFT = (
    "github.event.pull_request.draft == true && "
    "!contains(github.event.pull_request.labels.*.name, 'ci:run') && "
    "!contains(github.event.pull_request.labels.*.name, 'ci:full')"
)
DRAFT_NEEDING_TESTS = DRAFT + " && needs.scope.outputs.tests-needed != 'no'"


def test_a_draft_pr_runs_no_shard_and_never_reports_the_required_checks() -> None:
    """#1192: a draft without `ci:full` runs `checks-fast` only. Its aggregator must then
    report under a name other than the required `checks`, so such a run can never satisfy
    it; every other run (non-draft or labelled PR, push) reports `checks` as before."""
    shard = _job("pytest-shard", "checks")
    assert f"if: needs.scope.outputs.tests-needed != 'no' && !({DRAFT})" in shard
    assert "needs: scope" in shard  # #1753: shards do not wait for checks-fast
    checks = _job("checks", "claims")
    assert (
        "name: ${{ "
        + NOISE
        + " && 'checks (label event, no run)' || (("
        + DRAFT_NEEDING_TESTS
        + ") && 'checks (draft, no shards)' || 'checks') }}"
    ) in checks
    # the step's draft branch tests the same condition, so the name and the exit agree
    assert 'if [ "${{ ' + DRAFT_NEEDING_TESTS + ' }}" = "true" ]; then' in checks


def test_a_label_starts_the_full_run_and_ready_for_review_starts_none() -> None:
    """#1192: ready_pr labels a draft `ci:full` to get the full run as a pull_request run
    (a dispatched run never shows on the PR); marking ready must not start a second full
    run of the same head."""
    text = CI.read_text()
    on = text[text.index("\non:\n") : text.index("\nconcurrency:\n")]
    assert "    types: [opened, synchronize, reopened, labeled]\n" in on  # no `unlabeled` (#1753)
    assert "ready_for_review]" not in on and "workflow_dispatch:" not in on


def test_only_a_push_to_main_may_skip_the_shards_on_a_tested_tree() -> None:
    """#1192: main skips the shards only on the exact word `skip`; a failed lookup reads as
    `run`. The lookup sits in the push-to-main branch alone, not on PRs or `train/**`."""
    fast = _job("scope", "checks-fast")
    assert (
        'elif [ "${{ github.event_name }}" = "push" ] && '
        '[ "${{ github.ref }}" = "refs/heads/main" ]; then\n'
        '            decision=$(python3 scripts/ci_tested_tree.py "$GITHUB_SHA") '
        "|| decision=run\n"
        '            if [ "$decision" = "skip" ]; then\n'
    ) in fast
    assert fast.count('ci_tested_tree.py "') == 1


def test_pytest_shard_matrix_sets_the_index_and_count_env() -> None:
    """Each shard tells `tests/conftest.py`'s bucketing hook which slice it is."""
    text = CI.read_text()
    shard = text[text.index("\n  pytest-shard:\n") : text.index("\n  checks:\n")]
    assert "matrix:\n        shard: ${{ fromJSON(needs.scope.outputs.shards) }}" in shard
    assert "PYTEST_SHARD_COUNT: ${{ needs.scope.outputs.shard-count }}" in shard
    assert "PYTEST_SHARD_INDEX: ${{ matrix.shard }}" in shard
    assert "fail-fast: false" in shard


def test_shard_count_matches_the_matrix_length() -> None:
    """The workflow-level `PYTEST_SHARD_COUNT` and the scope's default (full-suite) shard
    list must agree, or some shard index would never be requested (or some would be
    requested but unassigned). A targeted PR run overrides both to one shard (#3795)."""
    text = CI.read_text()
    m = re.search(r"^  PYTEST_SHARD_COUNT:\s*(\d+)", text, re.MULTILINE)
    assert m, "no workflow-level PYTEST_SHARD_COUNT"
    count = int(m.group(1))
    scope = _scope_step()
    m = re.search(r"^\s+shards='\[([^\]]+)\]'$", scope, re.MULTILINE)
    assert m, "no default shard matrix"
    assert [int(x) for x in m.group(1).split(",")] == list(range(count))
    assert f"          shard_count={count}\n" in scope


def test_only_a_pr_runs_a_targeted_subset_and_the_label_or_a_failed_mapping_runs_it_all() -> None:
    """#3795: the shards run the mapped test files in one shard only on a `pull_request`
    event whose tests are needed, with no `ci:full` label and a non-empty diff, and only on
    the exact first word `files` from `ready_pr.py --ci-scope`. Pushes to main and
    `train/**` keep the 10-shard full suite; anything else (a core path, a failed mapping)
    falls through to it."""
    scope = _scope_step()
    start = 'if [ "${{ github.event_name }}" = "pull_request" ] && [ "$needed"'
    gate = scope[scope.index(start) :]
    gate = gate[: gate.index('echo "Tests needed')]
    assert '[ "$needed" = "yes" ]' in gate
    assert '[ "$FORCE_FULL" != "true" ]' in gate
    force = "FORCE_FULL: ${{ contains(github.event.pull_request.labels.*.name, 'ci:full') }}"
    assert force in scope
    assert "python3 scripts/ready_pr.py --ci-scope" in gate
    assert '= "files" ]' in gate
    # the shard count is narrowed in this one place (after the `files` word), never on a push
    assert scope.count("shard_count=$n\n") == 1
    assert gate.index("shard_count=$n") > gate.index('= "files" ]')
    assert 'echo "test_args=$test_args" >> "$GITHUB_OUTPUT"' in scope


def test_the_shard_runs_the_mapped_files_without_shell_evaluation() -> None:
    """The file list reaches pytest as an env var split into an array, never as shell text."""
    text = CI.read_text()
    shard = text[text.index("\n  pytest-shard:\n") : text.index("\n  checks:\n")]
    assert "TEST_ARGS: ${{ needs.scope.outputs.test-args }}" in shard
    assert 'read -ra targets <<< "$TEST_ARGS"' in shard
    assert '"${targets[@]}"' in shard
    assert "${{ needs.scope.outputs.test-args }}" not in shard.split("run:")[1]


def test_pytest_shard_skips_with_checks_fast_when_no_tests_needed() -> None:
    """A docs-only PR must skip every shard too, not just the fast job's own Tests step."""
    text = CI.read_text()
    shard = text[text.index("\n  pytest-shard:\n") : text.index("\n  checks:\n")]
    assert "if: needs.scope.outputs.tests-needed != 'no'" in shard


def test_uv_cache_is_keyed_on_the_lock_and_only_main_saves_it() -> None:
    """#582: restore everywhere, save only on main, so a train batch cannot poison it."""
    text = CI.read_text()
    assert "enable-cache: true" in text
    assert "cache-dependency-glob: uv.lock" in text
    assert "save-cache: ${{ github.ref == 'refs/heads/main' }}" in text
    assert "uv sync --locked" in text


def _scope_step() -> str:
    text = CI.read_text()
    return text[text.index("\n  scope:\n") : text.index("\n  checks-fast:\n")]


def test_a_pr_missing_the_dashboard_ignores_tests_dashboard_and_every_push_runs_it() -> None:
    """#3221 (owner 2026-11-07): on a PR, tests/dashboard runs only when the diff touches
    the dashboard. The scope starts at `yes` and only a PR's diff can set `no`, so a push
    to main or `train/**` always runs it; the shard ignores it only on an explicit `no`."""
    scope = _scope_step()
    assert "dashboard-tests: ${{ steps.scope.outputs.dashboard }}" in scope
    assert "          dashboard=yes\n" in scope
    pr_branch = scope[scope.index('"pull_request" ]; then') : scope.index("elif")]
    assert (
        "dashboard=$(printf '%s\\n' \"$files\" | "
        "python3 scripts/ci_tested_tree.py --dashboard-tests-needed)"
    ) in pr_branch
    # Assigned twice only: the default and the PR diff.
    assert len(re.findall(r"^\s+dashboard=", scope, re.MULTILINE)) == 2, scope
    assert 'echo "dashboard=$dashboard" >> "$GITHUB_OUTPUT"' in scope
    text = CI.read_text()
    shard = text[text.index("\n  pytest-shard:\n") : text.index("\n  checks:\n")]
    assert (
        "uv run pytest -n auto --dist worksteal --durations=0 --durations-min=1.0 "
        "${{ needs.scope.outputs.dashboard-tests == 'no' && '--ignore=tests/dashboard' || '' }}"
    ) in shard
    assert text.count("--ignore=") == 1


def test_the_kill_action_test_still_gates_every_pr() -> None:
    """Safety review of #3221: the Book page's "Stop this book now" test guards the
    `paper kill` path, so it lives outside the tests/dashboard the PR shards ignore."""
    tests = CI.parents[2] / "tests"
    kept = tests / "execution" / "test_book_actions.py"
    assert "from tradepartner.dashboard import book_actions" in kept.read_text()
    assert not (tests / "dashboard" / "test_book_actions.py").exists()


def test_a_targeted_run_is_never_named_like_a_full_shard() -> None:
    """#3795: main's tested-tree lookup reads `pytest-shard (0..9)` as "the full suite passed
    on this head". A targeted run, even over ten shards, must report under another name, so a
    subset never lets a push to main skip the full suite."""
    text = CI.read_text()
    shard = text[text.index("\n  pytest-shard:\n") : text.index("\n  checks:\n")]
    assert (
        "name: ${{ needs.scope.outputs.test-args != '' && "
        "format('pytest-targeted ({0})', matrix.shard) || "
        "format('pytest-shard ({0})', matrix.shard) }}"
    ) in shard
    assert "pytest-targeted" in Path(CI.parents[2] / "scripts" / "ready_pr.py").read_text()


def test_checks_fast_scans_the_commit_range_for_secrets() -> None:
    """#3619: the pre-commit `gitleaks` hook is `protect --staged`, which scans nothing on
    a CI checkout (nothing is staged). `checks-fast` runs a pinned, checksum-verified
    gitleaks over the PR's commit range (and main's full history) instead, redacted."""
    fast = _job("checks-fast", "pytest-shard")
    assert "fetch-depth: 0" in fast
    assert "gitleaks git" in fast
    assert "--redact" in fast
    assert "gitleaks_8.21.2_linux_x64.tar.gz" in fast
    assert "| sha256sum -c -)" in fast
    assert fast.count('--log-opts="--diff-merges=first-parent ') == 3
    hygiene = [ln.strip() for ln in fast.splitlines() if "pre-commit run" in ln]
    assert hygiene == [
        "run: SKIP=no-commit-to-branch,gitleaks,ruff-check,ruff-format "
        "uv run pre-commit run --all-files"
    ], hygiene


# --- #3619: the secret-scan step, run for real on a throwaway repo -------------------

# The official checksums for the pinned release (gitleaks_8.21.2_checksums.txt, re-read
# 2026-12-03). The step itself pins linux_x64; a macOS laptop runs the same script with
# only the tarball name and checksum swapped for its own platform's.
_GITLEAKS_TARBALLS = {
    ("Linux", "x86_64"): (
        "gitleaks_8.21.2_linux_x64.tar.gz",
        "5bc41815076e6ed6ef8fbecc9d9b75bcae31f39029ceb55da08086315316e3ba",
    ),
    ("Darwin", "arm64"): (
        "gitleaks_8.21.2_darwin_arm64.tar.gz",
        "cad3de5dc9a4d5447d967a70a4d49499c557f04db028274cc324f9ff983f6502",
    ),
}


def _secret_scan_script() -> str:
    """The `run: |` block of the `Secret scan` step, dedented, for this platform."""
    fast = _job("checks-fast", "pytest-shard")
    lines = fast.splitlines()
    start = next(i for i, ln in enumerate(lines) if "name: Secret scan" in ln)
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    indent = len(lines[run + 1]) - len(lines[run + 1].lstrip())
    body: list[str] = []
    for ln in lines[run + 1 :]:
        if ln.strip() and len(ln) - len(ln.lstrip()) < indent:
            break
        body.append(ln[indent:])
    script = "\n".join(body) + "\n"
    pinned_name, pinned_sum = _GITLEAKS_TARBALLS[("Linux", "x86_64")]
    assert pinned_name in script and pinned_sum in script, "the step's pin moved; update both"
    name, digest = _GITLEAKS_TARBALLS[(platform.system(), platform.machine())]
    return script.replace(pinned_name, name).replace(pinned_sum, digest)


def _fake_token() -> str:
    """A GitHub-token-shaped string built at run time, as gitleaks' own rule tests build
    theirs (prefix plus 36 random alphanumerics), so no file in this repo holds one."""
    rng = random.Random(3619)
    alphabet = string.ascii_letters + string.digits
    return "gh" + "p_" + "".join(rng.choice(alphabet) for _ in range(36))


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _commit(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"add {name}")


def _repo_with_main(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "README.md", "hello\n")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "switch", "-q", "-c", "feature")
    return repo


_RELEASE_URL = "https://github.com/gitleaks/gitleaks/releases/download/v8.21.2/"

_SCAN_RUNS_HERE = pytest.mark.skipif(
    (platform.system(), platform.machine()) not in _GITLEAKS_TARBALLS
    or shutil.which("sha256sum") is None,
    reason="needs sha256sum and a platform listed in _GITLEAKS_TARBALLS",
)


@pytest.fixture(scope="session")
def gitleaks_tarball(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The pinned release tarball for this platform, downloaded once per session (per
    xdist worker). A download that fails (no network, a GitHub outage or rate limit)
    skips the scan tests instead of turning a full-suite run red with no code change;
    the CI step itself still fails closed on a failed download. The bytes are not
    checked here: the step's own `sha256sum -c -` checks them on every run."""
    name, _ = _GITLEAKS_TARBALLS[(platform.system(), platform.machine())]
    target = tmp_path_factory.mktemp("gitleaks-release") / name
    try:
        with urllib.request.urlopen(_RELEASE_URL + name, timeout=60) as response:
            target.write_bytes(response.read())
    except (OSError, TimeoutError) as exc:  # URLError and HTTPError are OSErrors
        pytest.skip(f"could not download {name} ({exc}); the scan tests need the release")
    return target


def _offline_curl(bin_dir: Path, tarball: Path) -> None:
    """A `curl` stand-in that writes the session's cached tarball to `--output`, so the
    step's script runs as written apart from the download itself."""
    bin_dir.mkdir(exist_ok=True)
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'while [ $# -gt 0 ]; do if [ "$1" = --output ]; then out="$2"; shift; fi; shift; done\n'
        f'cp "{tarball}" "$out"\n'
    )
    curl.chmod(0o755)


def _run_scan(
    repo: Path,
    tmp_path: Path,
    tarball: Path,
    event: str,
    ref: str,
    script: str | None = None,
) -> subprocess.CompletedProcess[str]:
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir(exist_ok=True)
    bin_dir = tmp_path / "bin"
    _offline_curl(bin_dir, tarball)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "EVENT_NAME": event,
        "BASE_REF": "main",
        "REF": ref,
    }
    return subprocess.run(
        ["bash", "-c", script if script is not None else _secret_scan_script()],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


@_SCAN_RUNS_HERE
def test_the_secret_scan_fails_a_pr_that_adds_then_removes_a_token(
    tmp_path: Path, gitleaks_tarball: Path
) -> None:
    """A token added in one commit and deleted in the next is still in the PR's range:
    the step exits non-zero, and `--redact` keeps the token out of the log."""
    repo = _repo_with_main(tmp_path)
    token = _fake_token()
    _commit(repo, "settings.py", f'GITHUB_TOKEN = "{token}"\n')
    _commit(repo, "settings.py", "GITHUB_TOKEN = None\n")
    done = _run_scan(repo, tmp_path, gitleaks_tarball, "pull_request", "refs/pull/1/merge")
    log = done.stdout + done.stderr
    assert done.returncode == 1, log
    assert "leaks found: 1" in log, log
    assert token not in log


@_SCAN_RUNS_HERE
def test_the_secret_scan_passes_a_clean_pr_and_scans_main_in_full(
    tmp_path: Path, gitleaks_tarball: Path
) -> None:
    repo = _repo_with_main(tmp_path)
    _commit(repo, "settings.py", "GITHUB_TOKEN = None\n")
    clean = _run_scan(repo, tmp_path, gitleaks_tarball, "pull_request", "refs/pull/1/merge")
    assert clean.returncode == 0, clean.stdout + clean.stderr
    # main's scan reads main's history only: a token on another fetched branch is not its finding
    _git(repo, "switch", "-q", "-c", "stray", "main")
    _commit(repo, "stray.py", f'T = "{_fake_token()}"\n')
    _git(repo, "switch", "-q", "main")
    main_only = _run_scan(repo, tmp_path, gitleaks_tarball, "push", "refs/heads/main")
    assert main_only.returncode == 0, main_only.stdout + main_only.stderr
    # the same token on main, outside any PR range, is found by main's full-history scan
    _commit(repo, "old.py", f'T = "{_fake_token()}"\n')
    on_main = _run_scan(repo, tmp_path, gitleaks_tarball, "push", "refs/heads/main")
    assert on_main.returncode == 1, on_main.stdout + on_main.stderr
    # a train push scans its range over main: the main commit is outside it
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "switch", "-q", "-c", "train/1")
    _commit(repo, "x.py", "x = 1\n")
    train = _run_scan(repo, tmp_path, gitleaks_tarball, "push", "refs/heads/train/1")
    assert train.returncode == 0, train.stdout + train.stderr


@_SCAN_RUNS_HERE
def test_the_secret_scan_fails_closed_on_an_unknown_event(
    tmp_path: Path, gitleaks_tarball: Path
) -> None:
    repo = _repo_with_main(tmp_path)
    done = _run_scan(repo, tmp_path, gitleaks_tarball, "workflow_dispatch", "refs/heads/feature")
    assert done.returncode == 1
    assert "no commit range is defined" in done.stderr


@_SCAN_RUNS_HERE
def test_the_secret_scan_fails_closed_on_a_checksum_mismatch(
    tmp_path: Path, gitleaks_tarball: Path
) -> None:
    repo = _repo_with_main(tmp_path)
    _commit(repo, "settings.py", "GITHUB_TOKEN = None\n")
    _, digest = _GITLEAKS_TARBALLS[(platform.system(), platform.machine())]
    script = _secret_scan_script().replace(digest, "0" * 64)
    done = _run_scan(repo, tmp_path, gitleaks_tarball, "pull_request", "refs/pull/1/merge", script)
    assert done.returncode != 0
    assert not (tmp_path / "runner" / "gitleaks-bin" / "gitleaks").exists()


@_SCAN_RUNS_HERE
def test_the_secret_scan_reads_a_token_typed_while_resolving_a_merge_conflict(
    tmp_path: Path, gitleaks_tarball: Path
) -> None:
    """A merge commit has no patch of its own in a plain `git log -p`, so a key added
    only in a conflict resolution was invisible; `--diff-merges=first-parent` shows it."""
    repo = _repo_with_main(tmp_path)
    _commit(repo, "f.py", "a = 1\n")
    _git(repo, "switch", "-q", "main")
    _commit(repo, "f.py", "a = 2\n")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "switch", "-q", "feature")
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "merge", "-q", "main"],
        cwd=repo,
        capture_output=True,
        check=False,  # the conflict is the point
    )
    token = _fake_token()
    (repo / "f.py").write_text(f'a = 3\nT = "{token}"\n')
    _git(repo, "add", "f.py")
    _git(repo, "commit", "-q", "--no-edit")
    done = _run_scan(repo, tmp_path, gitleaks_tarball, "pull_request", "refs/pull/1/merge")
    log = done.stdout + done.stderr
    assert done.returncode == 1, log
    assert token not in log


# --- #3649: every job time-boxed, every action pinned by commit ----------------------


def _job_names() -> list[str]:
    text = CI.read_text()
    jobs = text[text.index("\njobs:\n") :]
    return re.findall(r"^  ([A-Za-z_][A-Za-z0-9_-]*):$", jobs, flags=re.M)


def test_every_job_has_a_timeout() -> None:
    """#3649: a hung step fails at the job's own limit, not at GitHub's 6 hours, which would
    hold a runner and stall the merge train."""
    names = _job_names()
    assert names == ["scope", "checks-fast", "pytest-shard", "checks", "claims"], names
    text = CI.read_text()
    bodies = {
        name: text[text.index(f"\n  {name}:\n") : text.index(f"\n  {nxt}:\n")]
        for name, nxt in itertools.pairwise(names)
    }
    bodies[names[-1]] = text[text.index(f"\n  {names[-1]}:\n") :]
    missing = [
        name
        for name, body in bodies.items()
        if not re.search(r"^    timeout-minutes: \d+$", body, re.M)
    ]
    assert not missing, missing


def test_every_action_is_pinned_by_commit_sha() -> None:
    """#3649: a moved or hijacked tag cannot change what CI runs; the comment names the
    release the SHA was read from (`git ls-remote --tags`), so a bump stays readable."""
    for workflow in CI.parent.glob("*.y*ml"):
        uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)(.*)$", workflow.read_text(), flags=re.M)
        assert uses, workflow
        for ref, rest in uses:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), (workflow.name, ref)
            assert re.fullmatch(r"\s+# v\d+\.\d+\.\d+", rest), (workflow.name, ref, rest)
