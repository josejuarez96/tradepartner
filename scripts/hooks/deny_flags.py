#!/usr/bin/env python3
"""PreToolUse hook (Bash): refuse the git and gh flags no agent may use (#3321).

`.claude/settings.json`'s `deny` entries are prefix matches, so `git commit -m x
--no-verify` or `git push -u origin main` slip past them. This hook tokenises the whole
command (every simple command in it, `bash -c` strings included) and blocks:

- `git commit` with `--no-verify` or `-n` (alone or in a short-flag cluster such as `-an`);
- `git push` with `--no-verify`, any force (`--force`, `--force-with-lease`,
  `--force-if-includes`, `-f` or a cluster holding it, a `+` refspec), `--mirror`, or a
  refspec whose target is `main`;
- `git merge` with `--no-verify`;
- `gh pr merge` with `--admin` (the ruleset bypass is the owner's alone, in his own shell).

Exit 2 with the reason on stderr blocks the call (Claude Code's hook contract); exit 0
lets it through. The prefix denies in settings stay as a second layer. Standard library
only, so it runs under any `python3` before `uv` has synced anything.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Iterator, Sequence

PROTECTED = ("main", "refs/heads/main")
#: Tokens that may sit before the real program: launchers and wrappers.
LAUNCHERS = frozenset({"uv", "run", "--frozen", "env", "command", "exec", "time", "nohup"})
SHELLS = frozenset({"bash", "sh", "zsh"})
#: git's global options that take a value (`git -C dir push`).
GIT_GLOBAL_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
#: `git commit` short options whose value follows (in the cluster or as the next token).
COMMIT_SHORT_VALUE = frozenset("mFCctS")
COMMIT_LONG_VALUE = frozenset(
    {"--message", "--file", "--reuse-message", "--reedit-message", "--template", "--author"}
)
PUSH_VALUE = frozenset({"-o", "--push-option", "--repo", "--receive-pack", "--exec"})
FORCE_LONG = ("--force", "--force-with-lease", "--force-if-includes")
_PUNCT = ";&|()"
_RISKY_LINE = re.compile(r"--no-verify|--admin\b|--force|\bgit\s+push\b.*\bmain\b")


def segments(command: str) -> list[list[str]]:
    """The simple commands of a shell line, each as its tokens.

    Raises ValueError on a line shlex cannot split (an unbalanced quote).
    """
    lex = shlex.shlex(command, posix=True, punctuation_chars=_PUNCT)
    lex.whitespace_split = True
    out: list[list[str]] = [[]]
    for token in lex:
        if token and all(c in _PUNCT for c in token):
            out.append([])
        else:
            out[-1].append(token)
    return [s for s in out if s]


def _program(tokens: Sequence[str]) -> list[str]:
    """The tokens from the real program on: launchers and `X=Y` assignments dropped."""
    i = 0
    while i < len(tokens) and (
        tokens[i] in LAUNCHERS or ("=" in tokens[i] and not tokens[i].startswith("-"))
    ):
        i += 1
    return list(tokens[i:])


def _git_subcommand(args: Sequence[str]) -> tuple[str, list[str]] | None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in GIT_GLOBAL_VALUE else 1
    return (args[i], list(args[i + 1 :])) if i < len(args) else None


def _commit_problems(args: Sequence[str]) -> Iterator[str]:
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return
        if arg == "--no-verify":
            yield "git commit --no-verify skips the hooks"
        elif arg in COMMIT_LONG_VALUE:
            i += 1
        elif arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            for pos, flag in enumerate(arg[1:]):
                if flag == "n":
                    yield f"git commit {arg} holds -n (--no-verify), which skips the hooks"
                    break
                if flag in COMMIT_SHORT_VALUE:
                    if pos == len(arg) - 2:
                        i += 1  # the value is the next token
                    break
        i += 1


def _push_problems(args: Sequence[str]) -> Iterator[str]:
    positional: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            positional += args[i + 1 :]
            break
        if arg == "--no-verify":
            yield "git push --no-verify skips the pre-push guard"
        elif arg.split("=", 1)[0] in FORCE_LONG:
            yield f"git push {arg} rewrites remote history"
        elif arg == "--mirror":
            yield "git push --mirror can overwrite main"
        elif arg in PUSH_VALUE:
            i += 1
        elif arg.startswith("-") and not arg.startswith("--") and "f" in arg[1:]:
            yield f"git push {arg} holds -f (force)"
        elif not arg.startswith("-"):
            positional.append(arg)
        i += 1
    for refspec in positional[1:]:  # the first is the remote
        if refspec.startswith("+"):
            yield f"git push {refspec}: a + refspec forces"
        target = refspec.lstrip("+").rsplit(":", 1)[-1]
        if target in PROTECTED:
            yield f"git push {refspec} targets main; push a branch and open a PR"


def _gh_admin_merge(args: Sequence[str]) -> bool:
    """`gh [-R repo] pr merge ... --admin`, global repo flags allowed before `pr`."""
    rest = list(args)
    while rest and rest[0].startswith("-"):
        rest = rest[2:] if rest[0] in ("-R", "--repo") else rest[1:]
    admin = any(a == "--admin" or a.startswith("--admin=") for a in rest[2:])
    return rest[:2] == ["pr", "merge"] and admin


def problems(tokens: Sequence[str], depth: int = 0) -> list[str]:
    """Why one simple command is refused; empty when it may run."""
    prog = _program(tokens)
    if not prog:
        return []
    name = prog[0].rsplit("/", 1)[-1]
    if name in SHELLS and depth < 3:
        for i, tok in enumerate(prog[1:-1], start=1):
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok:
                return check(prog[i + 1], depth + 1)
        return []
    if name == "git":
        sub = _git_subcommand(prog[1:])
        if sub is None:
            return []
        verb, args = sub
        if verb == "commit":
            return list(_commit_problems(args))
        if verb == "push":
            return list(_push_problems(args))
        if verb == "merge" and "--no-verify" in args:
            return ["git merge --no-verify skips the hooks"]
        return []
    if name == "gh" and _gh_admin_merge(prog[1:]):
        return ["gh pr merge --admin uses the ruleset bypass, the owner's alone"]
    return []


def check(command: str, depth: int = 0) -> list[str]:
    """Every refusal for a whole shell line, in order."""
    try:
        parts = segments(command)
    except ValueError:
        # an unbalanced quote somewhere (often an apostrophe in a heredoc body): check
        # line by line, and a line that still cannot be split by its risky words alone
        found: list[str] = []
        for line in command.splitlines():
            try:
                found += [p for part in segments(line) for p in problems(part, depth)]
            except ValueError:
                if _RISKY_LINE.search(line):
                    found.append(f"cannot split safely and names a guarded flag: {line.strip()}")
        return found
    return [p for part in parts for p in problems(part, depth)]


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0
    if not isinstance(payload, dict) or payload.get("tool_name", "Bash") != "Bash":
        return 0
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return 0
    found = check(command)
    if not found:
        return 0
    lines = "\n".join(f"- {p}" for p in found)
    print(
        f"Blocked by scripts/hooks/deny_flags.py (CLAUDE.md rule 1, #3321):\n{lines}",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
