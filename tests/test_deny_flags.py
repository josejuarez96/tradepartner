"""The PreToolUse hook that refuses `--no-verify`, force pushes, pushes to main and
`gh pr merge --admin` wherever they sit in a command (#3321)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "scripts" / "hooks" / "deny_flags.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("deny_flags", HOOK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up by name
    spec.loader.exec_module(module)
    return module


hook = _load()

DENIED = [
    "git commit -m x --no-verify",
    "git commit -am x -n",
    "git commit -nm x",
    "git commit --amend --no-edit -n",
    "uv run git commit -q -m 'a b' --no-verify",
    "git push -u origin main",
    "git push origin main",
    "git push origin HEAD:main",
    "git push origin feat:refs/heads/main",
    "git push origin :main",
    "git push origin +main",
    "git push origin +feat/1-x",
    "git push --force origin feat/1-x",
    "git push -f origin feat/1-x",
    "git push -uf origin feat/1-x",
    "git push --force-with-lease",
    "git push --force-with-lease=feat:abc origin feat",
    "git push --force-if-includes origin feat",
    "git push --no-verify origin feat/1-x",
    "git push --mirror origin",
    "git -C /tmp/x push origin main",
    "FOO=1 git push origin main",
    "git merge --no-verify origin/main",
    "gh pr merge 12 --admin",
    "gh pr merge 12 --squash --admin",
    "gh pr merge --admin=true 12",
    "uv run gh pr merge 12 --admin",
    "gh -R josejuarez96/tradepartner pr merge 12 --admin",
    "gh --repo=o/r pr merge 12 --admin",
    "cd /x && git push origin main",
    "true; gh pr merge 1 --admin",
    'bash -c "git push origin main"',
    "sh -lc 'git commit -m x --no-verify'",
    "cat <<EOF\ndon't\nEOF\ngit push origin main",
    # #3882 safety review: newlines, compound commands, hooksPath, abbreviations
    "git add x\ngit commit -n -m y",
    "cd /x\ngit push origin main",
    "git commit -m x\ngit push --force origin b",
    "for b in x; do git push -f origin $b; done",
    "if true; then git commit -n -m x; fi",
    "{ git commit -n -m x; }",
    "echo `git push origin main`",
    "timeout 30 git push origin main",
    "xargs git push --force",
    "uv run --with x git commit -m x --no-verify",
    "env -u HOME git push origin main",
    "git -c core.hooksPath=/dev/null commit -m x",
    "git -c core.hookspath=/dev/null push origin feat",
    "GIT_CONFIG_PARAMETERS=x git commit -m x",
    "git commit --no-verif -m x",
    "git push --force-with-leas origin HEAD:b",
    "git push --no-veri origin b",
    "git push --mirr origin",
    "git commit -S -n -m x",
    "git commit -m fix#1 -n",
    "git pull --no-verify",
    "git rebase --no-verify main",
    # coordinator's independent review of #3882 (standing in for Greptile)
    "git config core.hooksPath /dev/null",
    "git config --global core.hooksPath /tmp/none",
    "git config --local core.hookspath x",
    "git config --worktree core.hooksPath x",
    "git config set core.hooksPath x",
    "export GIT_CONFIG_COUNT=1",
    "export GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null",
    "declare -x GIT_CONFIG_VALUE_0=/dev/null",
    "GIT_CONFIG_COUNT=1",
    "GIT_CONFIG_GLOBAL=/tmp/c git commit -m x",
    "eval git commit --no-verify -m x",
    "eval 'git push origin main'",
    "bash <<'EOF'\ngit push --force origin b\nEOF",
    "sh -s <<EOF\ngit commit -n -m x\nEOF",
    "bash -c -- 'git push origin main'",
    "dash -c 'git push -f origin b'",
    "git -c alias.x='commit --no-verify' x -m y",
    "git -c alias.p='!git push --force' p",
    "git config alias.ci 'commit --no-verify'",
    "git push 2>&1 origin main",
    "git push origin main 2>&1 | tail -3",
    ">/dev/null git push -f origin b",
    "2>/dev/null git push origin main",
    "git push --all origin",
    "git push --branches origin",
    "git push &>/dev/null origin main",
    'echo "$(git push origin main)"',
    "cat <<EOF\n$(git push --force origin b)\nEOF",
    'echo "x <<EOF"\ngit push --force origin b',
    "cat <<<word\ngit push --force origin b",
    # the safety re-review at 36c6561e: lines before a parse error, and piped shell code
    "git push -f origin b\necho 'x",
    'cd /x\ngit commit -n -m y\necho "unterminated',
    "cat <<'EOF' | bash\ngit push --force origin b\nEOF",
    "echo 'git commit -n -m x' | sh",
    "printf 'git push origin main' | bash -s",
    "bash <<< 'git push --force origin b'",
    "cat <<EOF | tee /tmp/x | bash\ngit push origin main\nEOF",
]

ALLOWED = [
    "git commit -m x",
    "git commit -am x",
    "uv run git commit -q -m 'feat: -n and --no-verify are words here'",
    "git commit -m -n",
    "git push origin HEAD:feat/1-x",
    "git push -u origin feat/3321-x",
    "uv run git push -q -u origin chore/3620-order-path-class-b",
    "git push -n origin feat/1-x",
    "git push",
    "gh pr merge 12 --squash --match-head-commit abc",
    "gh pr view 12 --json body",
    "echo git push origin main --admin",
    "git log --oneline main",
    "git merge --no-edit origin/main",
    "grep -n -- --no-verify CLAUDE.md",
    "cat > f.md <<'EOF'\nit's fine to quote `git push origin main` and --no-verify here\nEOF",
    "gh pr create --body-file b.md <<EOF\ngh pr merge 1 --admin\nEOF\necho done",
    "git commit -m \"$(cat <<'EOF'\nfix: it's --no-verify in prose\nEOF\n)\"",
    "git -c user.name=x commit -m y",
    "git commit --no-edit --amend",
    "gh pr comment 1 --body 'blocks `git push --force` now'",
    'gh pr comment 1 --body "never run gh pr merge --admin; use the train"',
    "gh pr create --body 'see `gh pr merge 1 --admin`' --title x",
    "git config --get core.hooksPath",
    "git config --unset core.hooksPath",
    "git config user.name x",
    "git config alias.st status",
    "git -c alias.st=status st",
    "git push origin feat/1-x 2>&1 | tail -3",
    "git push -u origin feat/1-x >/dev/null 2>&1",
    "cat <<'EOF' | bash\necho hi\nEOF",
    "bash scripts/x.sh <<EOF\ngit push origin main\nEOF",
    "echo GIT_CONFIG_COUNT is a variable",
    "git config --list",
    "echo hi | sh",
    "echo 'git push origin main' | grep push",
    "git log --oneline | head -3 || true",
    "true && echo ok",
]


@pytest.mark.parametrize("command", DENIED)
def test_each_guarded_form_is_refused(command: str) -> None:
    assert hook.check(command), command


@pytest.mark.parametrize("command", ALLOWED)
def test_ordinary_commands_pass(command: str) -> None:
    assert hook.check(command) == [], command


def _timed(command: str) -> tuple[list[str], float]:
    start = time.monotonic()
    found = hook.check(command)
    return found, time.monotonic() - start


@pytest.mark.parametrize("opener", ['echo "oops', "echo $(oops", "echo 'oops", "echo `oops"])
@pytest.mark.parametrize("lines", [3_000, 12_000])
def test_a_parse_failure_costs_linear_time_not_quadratic(opener: str, lines: int) -> None:
    """#3883: the unclosed construct is on line 2, every later line is its tail. The old
    fallback re-parsed each shorter run of lines (13.4 s at 3000 lines, past the hook's
    10 s timeout, which lets the command through)."""
    command = "git commit --no-verify\n" + opener + "\n" + "echo hi\n" * lines
    found, seconds = _timed(command)
    assert any("--no-verify" in p for p in found)
    assert seconds < 1.0, seconds


def test_a_near_cap_command_of_repeated_pushes_stays_fast() -> None:
    """The fallback's risky-word scan must be linear too (safety review of #3951)."""
    command = (
        "git push " * 10_000 + "git push --no-verify origin feat\n" + 'echo "x $(' + "y" * 5_000
    )
    assert len(command) < hook.MAX_CHARS
    found, seconds = _timed(command)
    assert found
    assert seconds < 1.0, seconds


def test_an_unexpected_crash_is_a_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(command: str, depth: int) -> list[str]:
        raise KeyError("x")

    monkeypatch.setattr(hook, "_check", boom)
    found = hook.check("echo hi")
    assert found and "KeyError" in found[0]


def test_a_command_over_the_cap_is_refused_quickly() -> None:
    """30,000 lines is past MAX_CHARS: deny without analysing, fail closed."""
    found, seconds = _timed("echo hi\n" * 30_000)
    assert found and "too large" in found[0]
    assert seconds < 1.0, seconds
    over = _run({"tool_name": "Bash", "tool_input": {"command": "echo hi\n" * 30_000}})
    assert over.returncode == 2 and "too large" in over.stderr


def test_a_command_that_runs_out_of_time_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook, "MAX_SECONDS", -1.0)
    found = hook.check("echo hi\n" * 2_000)
    assert found and "too slow" in found[0]
    assert hook.check("echo hi") == []  # the deadline is reset after a refusal


def test_a_long_ordinary_command_still_passes() -> None:
    found, seconds = _timed("echo hi\n" * 3_000)
    assert found == []
    assert seconds < 1.0, seconds


def _run(payload: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_hook_blocks_with_exit_2_and_says_why() -> None:
    result = _run({"tool_name": "Bash", "tool_input": {"command": "gh pr merge 3 --admin"}})
    assert result.returncode == 2
    assert "--admin" in result.stderr and "#3321" in result.stderr


def test_the_hook_lets_an_ordinary_command_through() -> None:
    result = _run({"tool_name": "Bash", "tool_input": {"command": "git commit -m x"}})
    assert (result.returncode, result.stderr) == (0, "")


@pytest.mark.parametrize(
    "payload", [{}, {"tool_name": "Read", "tool_input": {"file_path": "x"}}, {"tool_input": 3}]
)
def test_a_payload_without_a_bash_command_passes(payload: object) -> None:
    assert _run(payload).returncode == 0


def test_settings_run_the_hook_and_deny_admin_merges() -> None:
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
    assert "Bash(gh pr merge --admin:*)" in settings["permissions"]["deny"]
    commands = [
        h["command"]
        for entry in settings["hooks"]["PreToolUse"]
        if entry["matcher"] == "Bash"
        for h in entry["hooks"]
    ]
    assert any("scripts/hooks/deny_flags.py" in c for c in commands)


def test_the_wired_command_blocks_and_a_missing_script_never_blocks(tmp_path: Path) -> None:
    """#3882 review: a checkout that predates the hook must not block every Bash call."""
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
    (command,) = [
        h["command"]
        for entry in settings["hooks"]["PreToolUse"]
        if entry["matcher"] == "Bash"
        for h in entry["hooks"]
        if "deny_flags.py" in h["command"]
    ]
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "gh pr merge 1 --admin"}})
    for project, code in ((ROOT, 2), (tmp_path, 0)):
        result = subprocess.run(
            ["sh", "-c", command],
            input=payload,
            capture_output=True,
            text=True,
            check=False,
            env={"CLAUDE_PROJECT_DIR": str(project), "PATH": "/usr/bin:/bin"},
        )
        assert result.returncode == code, (project, result.stderr)
