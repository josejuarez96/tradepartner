#!/usr/bin/env python3
"""PreToolUse hook (Bash): refuse the git and gh flags no agent may use (#3321).

`.claude/settings.json`'s `deny` entries are prefix matches, so `git commit -m x
--no-verify` or `git push -u origin main` slip past them. This hook reads the whole
command the way a POSIX shell splits it (quotes, redirects, heredocs, `$(...)` and
backticks) and checks every simple command in it, including the ones a shell would run
from `bash -c`, `eval`, a heredoc fed to a shell, or a git alias. It blocks:

- `git commit` with `--no-verify` or `-n` (alone or in a short-flag cluster such as `-an`);
- `git push` with `--no-verify`, any force (`--force*`, `-f` or a cluster holding it, a `+`
  refspec), `--mirror`, `--all` / `--branches`, or a refspec whose target is `main`;
- `git merge|pull|rebase` with `--no-verify`;
- anything that turns git's hooks off another way: `core.hooksPath` through `git -c` or
  `git config`, and the `GIT_CONFIG*` environment variables;
- `gh pr merge` with `--admin` (the ruleset bypass is the owner's alone, in his own shell).

Git accepts a unique prefix of a long option (`--no-verif`), so those count too. Exit 2
with the reason on stderr blocks the call (Claude Code's hook contract); exit 0 lets it
through. The prefix denies in settings stay as a second layer. Standard library only, so
it runs under any `python3` before `uv` has synced anything.
"""

from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

PROTECTED = ("main", "refs/heads/main")
#: Tokens that may sit before the real program: launchers, wrappers and shell keywords.
LAUNCHERS = frozenset(
    {"uv", "run", "env", "command", "exec", "time", "nohup", "nice", "xargs", "timeout", "sudo"}
    | {"do", "then", "else", "elif", "while", "until", "if", "!", "{", "}"}
)
#: Launcher options whose value is the next token (`uv run --with x`, `timeout -s KILL`).
LAUNCHER_VALUE = frozenset(
    {"--with", "--project", "--directory", "--python", "-p", "--env-file", "-u", "-n", "-I"}
    | {"-s", "--signal", "-k", "--kill-after"}
)
_DURATION = re.compile(r"^\d+(\.\d+)?[smhd]?$")
SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
#: Builtins that run their arguments as a command line.
EVALS = frozenset({"eval"})
#: Builtins that put a variable in the environment of later commands.
DECLARERS = frozenset({"export", "declare", "typeset", "readonly", "local"})
#: git's global options that take a value (`git -C dir push`).
GIT_GLOBAL_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
#: `git commit` short options whose value follows (in the cluster or as the next token).
COMMIT_SHORT_VALUE = frozenset("mFCct")
COMMIT_LONG_VALUE = frozenset(
    {"--message", "--file", "--reuse-message", "--reedit-message", "--template", "--author"}
)
PUSH_VALUE = frozenset({"-o", "--push-option", "--receive-pack", "--exec"})
#: Config that skips the hooks as surely as --no-verify does.
HOOK_CONFIG = "core.hookspath"
#: Environment variables through which git reads config (`GIT_CONFIG_KEY_0`, ...).
_GIT_CONFIG_ENV = re.compile(r"^GIT_CONFIG\w*$")
_CONFIG_READS = frozenset({"--get", "--get-all", "--get-regexp", "--list", "-l", "get", "list"})
_RISKY_LINE = re.compile(r"--no-verif|--admin\b|--force|core\.hookspath|GIT_CONFIG", re.IGNORECASE)
_GIT_PUSH = re.compile(r"\bgit\s+push\b", re.IGNORECASE)
_MAIN_WORD = re.compile(r"\bmain\b", re.IGNORECASE)


def _names_guarded_words(command: str) -> bool:
    """A linear scan for guarded words: the flags, or `main` after a `git push` on a line."""
    if _RISKY_LINE.search(command):
        return True
    for line in command.split("\n"):
        if time.monotonic() > _deadline:
            raise LimitError("took too long to scan")
        push = _GIT_PUSH.search(line)
        if push and _MAIN_WORD.search(line, push.end()):
            return True
    return False


MAX_DEPTH = 4
#: The hook's own limits, set far inside Claude Code's 10 s hook timeout (a timed-out hook
#: lets the command through). Above either one the command is refused, not analysed.
MAX_CHARS = 100_000
MAX_SECONDS = 3.0
_WORD_END = ("", " ", "\t", "\n", ";", "|", "&", ")")
_HEREDOC_OP = re.compile(r"<<(?P<tabs>-?)[ \t]*(?P<q>['\"]?)(?P<delim>[A-Za-z_][\w]*)(?P=q)")


class ParseError(ValueError):
    """An unbalanced construct; `pos` is where it starts."""

    def __init__(self, message: str, pos: int) -> None:
        super().__init__(message)
        self.pos = pos


class LimitError(Exception):
    """The command is too large, or took too long, to analyse."""


_deadline = float("inf")


# --- a POSIX-shell splitter -------------------------------------------------------------


@dataclass
class Command:
    """One simple command: its words (redirects dropped) and the bodies of its heredocs."""

    words: list[str] = field(default_factory=list)
    #: what the command reads on stdin from heredocs and here-strings (`<<<`)
    heredocs: list[str] = field(default_factory=list)
    #: the command whose output this one reads, when they are joined by `|`
    piped_from: Command | None = None


@dataclass
class Parsed:
    commands: list[Command]
    #: command lines a shell runs while expanding words: `$(...)` and backticks, also in
    #: double quotes and unquoted heredoc bodies, never in single quotes
    nested: list[str]


@dataclass
class _Heredoc:
    delim: str
    tabs: bool
    quoted: bool
    command: Command


class _Splitter:
    def __init__(self, text: str) -> None:
        self.s = text
        self.i = 0
        self.commands: list[Command] = [Command()]
        self.nested: list[str] = []
        self.word: list[str] = []
        self.in_word = False
        #: the next word is a redirect target ("target"), dropped, or a here-string
        #: ("here"), which is the command's stdin
        self.skip_word: str | None = None
        self.pending: list[_Heredoc] = []

    def peek(self, k: int = 0) -> str:
        j = self.i + k
        return self.s[j] if j < len(self.s) else ""

    def add(self, text: str) -> None:
        self.word.append(text)
        self.in_word = True

    def end_word(self) -> None:
        if self.in_word:
            if self.skip_word == "here":
                self.commands[-1].heredocs.append("".join(self.word))
                self.skip_word = None
            elif self.skip_word:
                self.skip_word = None
            else:
                self.commands[-1].words.append("".join(self.word))
        self.word = []
        self.in_word = False

    def end_command(self) -> None:
        self.end_word()
        if self.commands[-1].words or self.commands[-1].heredocs:
            self.commands.append(Command())

    def single_quoted(self) -> str:
        end = self.s.find("'", self.i + 1)
        if end < 0:
            raise ParseError("unterminated single quote", self.i)
        text = self.s[self.i + 1 : end]
        self.i = end + 1
        return text

    def substitution(self) -> str:
        """`$(...)` at `self.i`: its body, nested parentheses, single quotes and heredoc
        bodies (which may hold an apostrophe or a parenthesis) respected."""
        depth, j = 0, self.i + 1
        delims: list[tuple[str, bool]] = []
        while j < len(self.s):
            c = self.s[j]
            if c == "\\":
                j += 2
                continue
            if c == "<" and self.s.startswith("<<", j) and not self.s.startswith("<<<", j):
                m = _HEREDOC_OP.match(self.s, j)
                if m:
                    delims.append((m["delim"], bool(m["tabs"])))
                    j = m.end()
                    continue
            if c == "\n" and delims:
                j += 1
                for delim, tabs in delims:
                    while j < len(self.s):
                        end = self.s.find("\n", j)
                        line = self.s[j : end if end >= 0 else len(self.s)]
                        j = end + 1 if end >= 0 else len(self.s)
                        if (line.lstrip("\t") if tabs else line) == delim:
                            break
                delims = []
                continue
            if c == "'":
                k = self.s.find("'", j + 1)
                if k < 0:
                    raise ParseError("unterminated quote in $(...)", self.i)
                j = k + 1
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    body = self.s[self.i + 2 : j]
                    self.i = j + 1
                    return body
            j += 1
        raise ParseError("unterminated $(", self.i)

    def backtick(self) -> str:
        j = self.i + 1
        while j < len(self.s) and self.s[j] != "`":
            j += 2 if self.s[j] == "\\" else 1
        if j >= len(self.s):
            raise ParseError("unterminated backtick", self.i)
        body = self.s[self.i + 1 : j]
        self.i = j + 1
        return body

    def double_quoted(self) -> str:
        out: list[str] = []
        start = self.i
        self.i += 1
        while self.i < len(self.s):
            c = self.s[self.i]
            if c == '"':
                self.i += 1
                return "".join(out)
            if c == "\\" and self.peek(1) in '"\\$`\n':
                out.append(self.peek(1))
                self.i += 2
            elif c == "$" and self.peek(1) == "(":
                body = self.substitution()
                self.nested.append(body)
                out.append(f"$({body})")
            elif c == "`":
                body = self.backtick()
                self.nested.append(body)
                out.append(f"`{body}`")
            else:
                out.append(c)
                self.i += 1
        raise ParseError("unterminated double quote", start)

    def redirect(self) -> None:
        """A redirect operator at `self.i`; a fd number before it (`2>`) goes with it."""
        if self.in_word and "".join(self.word).isdigit():
            self.word, self.in_word = [], False
        else:
            self.end_word()
        if self.s.startswith("<<<", self.i):
            self.i += 3
            self.skip_word = "here"
            return
        if self.s.startswith("<<", self.i):
            self.i += 2
            tabs = self.peek() == "-"
            self.i += 1 if tabs else 0
            while self.peek() in (" ", "\t"):
                self.i += 1
            delim, quoted = self.heredoc_delimiter()
            self.pending.append(_Heredoc(delim, tabs, quoted, self.commands[-1]))
            return
        op = self.s[self.i]
        self.i += 1
        if (op == ">" and self.peek() in (">", "|")) or (op == "<" and self.peek() == ">"):
            self.i += 1
        if self.peek() == "&":  # `>&2`, `2>&1`, `<&-`
            self.i += 1
            while self.peek().isdigit() or self.peek() == "-":
                self.i += 1
            if self.peek() in _WORD_END:
                return
        self.skip_word = "target"

    def heredoc_delimiter(self) -> tuple[str, bool]:
        out: list[str] = []
        quoted = False
        while self.i < len(self.s) and self.s[self.i] not in " \t\n;|&<>()":
            c = self.s[self.i]
            if c == "'":
                out.append(self.single_quoted())
                quoted = True
            elif c == '"':
                out.append(self.double_quoted())
                quoted = True
            elif c == "\\":
                out.append(self.peek(1))
                quoted = True
                self.i += 2
            else:
                out.append(c)
                self.i += 1
        return "".join(out), quoted

    def read_heredocs(self) -> None:
        """At the start of the line after heredoc operators: read each body in turn."""
        for doc in self.pending:
            lines: list[str] = []
            while self.i < len(self.s):
                end = self.s.find("\n", self.i)
                line = self.s[self.i : end if end >= 0 else len(self.s)]
                self.i = end + 1 if end >= 0 else len(self.s)
                if (line.lstrip("\t") if doc.tabs else line) == doc.delim:
                    break
                lines.append(line)
            body = "\n".join(lines)
            doc.command.heredocs.append(body)
            if not doc.quoted:  # an unquoted body still expands `$(...)` and backticks
                self.nested += _expansions(body)
        self.pending = []

    def run(self) -> Parsed:
        steps = 0
        while self.i < len(self.s):
            steps += 1
            if steps % 512 == 0 and time.monotonic() > _deadline:
                raise LimitError("took too long to split")
            c = self.s[self.i]
            if c == "\n":
                self.end_command()
                self.i += 1
                if self.pending:
                    self.read_heredocs()
            elif c in " \t\r":
                self.end_word()
                self.i += 1
            elif c == "#" and not self.in_word:
                end = self.s.find("\n", self.i)
                self.i = end if end >= 0 else len(self.s)
            elif c == "\\":
                if self.peek(1) != "\n":
                    self.add(self.peek(1))
                self.i += 2
            elif c == "'":
                self.add(self.single_quoted())
            elif c == '"':
                self.add(self.double_quoted())
            elif c == "`":
                body = self.backtick()
                self.nested.append(body)
                self.add(f"`{body}`")
            elif c == "$" and self.peek(1) == "(":
                body = self.substitution()
                self.nested.append(body)
                self.add(f"$({body})")
            elif c == "&" and self.peek(1) == ">":  # `&>file`: both streams, one redirect
                self.end_word()
                self.i += 1
                self.redirect()
            elif c in "<>":
                self.redirect()
            elif c == "|" and self.peek(1) not in ("|", "&"):
                self.end_command()
                self.i += 1
                if len(self.commands) > 1:
                    self.commands[-1].piped_from = self.commands[-2]
            elif c in ";&|()":
                self.end_command()
                self.i += 2 if c in "&|" and self.peek(1) == c else 1
            else:
                self.add(c)
                self.i += 1
        self.end_command()
        if self.pending:
            self.read_heredocs()
        return Parsed([c for c in self.commands if c.words or c.heredocs], self.nested)


def _expansions(text: str) -> list[str]:
    """The `$(...)` and backtick bodies in an unquoted heredoc body."""
    found: list[str] = re.findall(r"`([^`]*)`", text)
    i = text.find("$(")
    while i >= 0:
        depth, j = 0, i + 1
        while j < len(text):
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
                if depth == 0:
                    found.append(text[i + 2 : j])
                    break
            j += 1
        i = text.find("$(", j)
    return found


def parse(command: str) -> Parsed:
    """The simple commands of a shell line. Raises ParseError on an unbalanced quote."""
    return _Splitter(command).run()


# --- the rules ------------------------------------------------------------------------------


def _split_program(tokens: Sequence[str]) -> tuple[list[str], list[str]]:
    """(the leading launchers, options, durations and `X=Y` assignments; the tokens from
    the real program on)."""
    i = 0
    launched = False
    while i < len(tokens):
        tok = tokens[i]
        if tok in LAUNCHERS:
            launched = True
        elif "=" in tok and not tok.startswith("-"):
            pass
        elif launched and tok.startswith("-"):
            i += 1 if tok in LAUNCHER_VALUE else 0
        elif launched and _DURATION.match(tok):
            pass
        else:
            break
        i += 1
    return list(tokens[:i]), list(tokens[i:])


def _abbrev(arg: str, full: str, shortest: int) -> bool:
    """`arg` names the long option `full`, as git's unique-prefix rule accepts it."""
    name = arg.split("=", 1)[0]
    return name.startswith("--") and len(name) >= shortest and full.startswith(name)


def _git_config_env(prefix: Sequence[str], prog: Sequence[str]) -> str | None:
    """A refusal when a command puts a `GIT_CONFIG*` variable in the environment: as an
    assignment before (or instead of) a program, or through `export` and the like."""
    declared = prog[1:] if prog and prog[0] in DECLARERS else []
    for tok in (*prefix, *declared):
        var = tok.split("=", 1)[0]
        if _GIT_CONFIG_ENV.match(var) and ("=" in tok or tok in declared):
            return f"{var} feeds git config (core.hooksPath can turn the hooks off)"
    return None


def _alias_problems(key: str, value: str, depth: int) -> list[str]:
    """A git alias runs `git <value>` (or the shell command after `!`)."""
    if not key.lower().startswith("alias."):
        return []
    line = value[1:] if value.startswith("!") else f"git {value}"
    return [f"git alias {key}: {p}" for p in check(line, depth + 1)]


def _git_global_problems(args: Sequence[str], depth: int) -> list[str]:
    """`git -c key=value` before the subcommand: hooksPath, or an alias that hides a flag."""
    found: list[str] = []
    for i, tok in enumerate(args):
        if not tok.startswith("-c") or tok.startswith("--"):
            continue
        setting = tok[2:] or (args[i + 1] if i + 1 < len(args) else "")
        key, _, value = setting.partition("=")
        if key.lower() == HOOK_CONFIG:
            found.append("git -c core.hooksPath skips the hooks as --no-verify does")
        found += _alias_problems(key, value, depth)
    return found


def _git_subcommand(args: Sequence[str]) -> tuple[str, list[str]] | None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in GIT_GLOBAL_VALUE else 1
    return (args[i], list(args[i + 1 :])) if i < len(args) else None


def _config_problems(args: Sequence[str], depth: int) -> list[str]:
    """`git config` that writes core.hooksPath (it persists, and a worktree's config is
    shared by every team), or an alias whose command hides a guarded flag."""
    if any(a in _CONFIG_READS or a.startswith("--unset") for a in args):
        return []
    if any(a.lower() == HOOK_CONFIG for a in args):
        return ["git config core.hooksPath turns the hooks off for every worktree"]
    for i, arg in enumerate(args):
        if arg.lower().startswith("alias."):
            return _alias_problems(arg, " ".join(args[i + 1 :]), depth)
    return []


def _commit_problems(args: Sequence[str]) -> Iterator[str]:
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return
        if _abbrev(arg, "--no-verify", 6):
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
    repo_named = False  # `--repo=<remote>` makes every positional a refspec
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            positional += args[i + 1 :]
            break
        if _abbrev(arg, "--repo", 5):
            repo_named = True
            i += 0 if "=" in arg else 1
        elif _abbrev(arg, "--no-verify", 6):
            yield "git push --no-verify skips the pre-push guard"
        elif arg.startswith("--force"):
            yield f"git push {arg} rewrites remote history"
        elif _abbrev(arg, "--mirror", 4):
            yield "git push --mirror can overwrite main"
        elif arg == "--all" or _abbrev(arg, "--branches", 4):
            yield f"git push {arg} pushes every branch, main included"
        elif arg in PUSH_VALUE:
            i += 1
        elif arg.startswith("-") and not arg.startswith("--") and "f" in arg[1:]:
            yield f"git push {arg} holds -f (force)"
        elif not arg.startswith("-"):
            positional.append(arg)
        i += 1
    for refspec in positional[0 if repo_named else 1 :]:  # else the first is the remote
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


#: Programs whose output is their arguments or their stdin, so a shell after `|` runs it.
_ECHOERS = frozenset({"echo", "printf"})
_CATS = frozenset({"cat", "tee"})


def _stdin_of(command: Command) -> list[str]:
    """The text a shell reading this command's stdin would run: its own heredocs and
    here-strings, and what `echo`, `printf` or `cat <<EOF` before a `|` prints."""
    texts = list(command.heredocs)
    source = command.piped_from
    if source is not None:
        _, prog = _split_program(source.words)
        name = prog[0].rsplit("/", 1)[-1] if prog else ""
        if name in _ECHOERS:
            texts.append(" ".join(a for a in prog[1:] if not a.startswith("-")))
        elif name in _CATS or not prog:
            texts += _stdin_of(source)  # `cat` and `tee` pass their stdin on
    return texts


def _shell_problems(prog: Sequence[str], command: Command, depth: int) -> list[str]:
    """`bash -c '...'` runs its string; a shell with no script named runs its stdin: a
    heredoc, a here-string, or what `echo` / `cat <<EOF` pipes into it."""
    args = list(prog[1:])
    for i, tok in enumerate(args):
        if tok == "--":
            break
        if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
            rest = [a for a in args[i + 1 :] if a != "--"]
            return check(rest[0], depth + 1) if rest else []
    if all(a.startswith("-") for a in args):  # no script named: it reads stdin
        return [p for body in _stdin_of(command) for p in check(body, depth + 1)]
    return []


def problems(command: Command, depth: int = 0) -> list[str]:
    """Why one simple command is refused; empty when it may run."""
    prefix, prog = _split_program(command.words)
    if why := _git_config_env(prefix, prog):
        return [why]
    if not prog:
        return []
    name = prog[0].rsplit("/", 1)[-1]
    if name in SHELLS:
        return _shell_problems(prog, command, depth)
    if name in EVALS:
        return check(" ".join(prog[1:]), depth + 1)
    if name == "git":
        found = _git_global_problems(prog[1:], depth)
        sub = _git_subcommand(prog[1:])
        if sub is None:
            return found
        verb, args = sub
        if verb == "commit":
            found += _commit_problems(args)
        elif verb == "push":
            found += _push_problems(args)
        elif verb == "config":
            found += _config_problems(args, depth)
        elif verb in ("merge", "pull", "rebase") and any(
            _abbrev(a, "--no-verify", 6) for a in args
        ):
            found.append(f"git {verb} --no-verify skips the hooks")
        return found
    if name == "gh" and _gh_admin_merge(prog[1:]):
        return ["gh pr merge --admin uses the ruleset bypass, the owner's alone"]
    return []


def check(command: str, depth: int = 0) -> list[str]:
    """Every refusal for a whole shell line, in order."""
    if depth > MAX_DEPTH:
        return ["commands nested too deeply to check"]
    if depth == 0:
        return _check_top(command)
    return _check(command, depth)


def _check_top(command: str) -> list[str]:
    """The outermost call: refuse what is too large, and anything that runs out of time."""
    global _deadline
    if len(command) > MAX_CHARS:
        return [f"command is over {MAX_CHARS} characters, too large to check safely"]
    _deadline = time.monotonic() + MAX_SECONDS
    try:
        return _check(command, 0)
    except (LimitError, RecursionError):
        return [f"command took over {MAX_SECONDS:g} s to check, too slow to check safely"]
    except Exception as err:  # a crash exits 1 and Claude Code lets the command through
        return [f"the hook failed on this command ({type(err).__name__}), so it is refused"]
    finally:
        _deadline = float("inf")


def _check(command: str, depth: int) -> list[str]:
    try:
        parsed = parse(command)
    except ParseError as err:
        # an unbalanced quote: bash still runs every line before the one it cannot read,
        # so check those lines once, and the rest by its risky words so a parsing gap
        # never lets a guarded flag through
        line = command.count("\n", 0, err.pos)
        found: list[str] = []
        if line:
            found = check("\n".join(command.split("\n", line)[:line]), depth + 1)
        if _names_guarded_words(command):
            found.append("cannot split the command safely and it names a guarded git/gh flag")
        return found
    found = [p for c in parsed.commands for p in problems(c, depth)]
    return found + [p for body in parsed.nested for p in check(body, depth + 1)]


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
