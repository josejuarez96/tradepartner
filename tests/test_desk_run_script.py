"""desk_run.sh: `--book` detection survives pipefail; the agents JSON builds from the real files."""

from __future__ import annotations

import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "desk_run.sh"


def _detect(tmp_path: Path, help_text: str) -> str:
    fake = tmp_path / "bin"
    fake.mkdir()
    uv = fake / "uv"
    # Long output with the flag first, so a `| grep -q` would close the pipe early.
    uv.write_text(f"#!/bin/bash\ncat <<'EOF'\n{help_text}EOF\n")
    uv.chmod(0o755)
    lines = [
        ln
        for ln in SCRIPT.read_text().splitlines()
        if ln.startswith(("PACKHELP=", 'if [[ "$PACKHELP"'))
    ]
    assert len(lines) == 2, lines
    head = "set -euo pipefail\nBOOK=fast; BOOKFLAG=()\n"
    prog = head + "\n".join(lines) + '\necho "${#BOOKFLAG[@]}"\n'
    out = subprocess.run(
        ["bash", "-c", prog],
        capture_output=True,
        text=True,
        env={"PATH": f"{fake}:/usr/bin:/bin"},
        check=True,
    )
    return out.stdout.strip()


def test_book_flag_found_in_long_help(tmp_path: Path) -> None:
    text = "--book NAME\n" + "filler line of help text\n" * 20000
    assert _detect(tmp_path, text) == "2"


def test_book_flag_absent(tmp_path: Path) -> None:
    assert _detect(tmp_path, "--other\n") == "0"


def test_agents_json_from_real_agent_files(tmp_path: Path) -> None:
    import json
    import sys

    root = SCRIPT.parents[1]
    out = tmp_path / "a.json"
    agents = root / ".claude" / "agents"
    files = [str(agents / "desk-analyst.md"), str(agents / "desk-skeptic.md")]
    script = str(root / "scripts" / "desk_agents_json.py")
    subprocess.run([sys.executable, script, str(out), *files], check=True)
    data = json.loads(out.read_text())
    assert set(data) == {"desk-analyst", "desk-skeptic"}
    a = data["desk-analyst"]
    assert a["model"] == "opus" and "Write" in a["tools"]
    assert "Bash(uv run tradepartner picks pack:*)" in a["tools"]
    assert a["prompt"].startswith("prompt_version: analyst-")
    assert "Write" not in data["desk-skeptic"]["tools"]
    assert "description" in a


def test_prompt_follows_double_dash_after_variadic_flags() -> None:
    lines = SCRIPT.read_text().splitlines()
    found = 0
    for i, ln in enumerate(lines):
        if ln.strip().startswith("--allowedTools"):
            assert lines[i + 1].strip().startswith('-- "$BRIEF'), lines[i + 1]
            found += 1
    assert found == 2


def test_draft_write_uses_absolute_edit_rule() -> None:
    text = SCRIPT.read_text()
    assert "Edit(/$DRAFT_ABS)" in text
    assert "Write($DRAFT)" not in text


def test_headless_claude_skips_mcp_servers_and_fast_min_is_lower() -> None:
    text = SCRIPT.read_text()
    assert "--restricted --strict-mcp-config" in text
    assert 'MIN_NAMES="${DESK_MIN_NAMES:-3}"' in text
    assert 'MIN_NAMES="${DESK_MIN_NAMES:-15}"' in text
