"""The PreToolUse hook that refuses `--no-verify`, force pushes, pushes to main and
`gh pr merge --admin` wherever they sit in a command (#3321)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "scripts" / "hooks" / "deny_flags.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("deny_flags", HOOK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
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
]


@pytest.mark.parametrize("command", DENIED)
def test_each_guarded_form_is_refused(command: str) -> None:
    assert hook.check(command), command


@pytest.mark.parametrize("command", ALLOWED)
def test_ordinary_commands_pass(command: str) -> None:
    assert hook.check(command) == [], command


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
