"""Build the --agents JSON for desk_run.sh from .claude/agents/desk-*.md.

`claude --restricted` ignores project customizations, so the desk agents are passed explicitly.
Usage: desk_agents_json.py OUT.json AGENT.md [AGENT.md ...]
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


def build(paths: list[Path]) -> dict[str, dict[str, object]]:
    """Map each agent file's frontmatter name to description, tools, model and prompt (the body)."""
    agents: dict[str, dict[str, object]] = {}
    for path in paths:
        m = re.match(r"---\n(.*?)\n---\n(.*)\Z", path.read_text(encoding="utf-8"), re.S)
        if not m:
            raise ValueError(f"{path}: no frontmatter")
        front: dict[str, str] = {}
        for line in m.group(1).splitlines():
            key, _, val = line.partition(":")
            front[key.strip()] = val.strip()
        entry: dict[str, object] = {
            "description": front["description"],
            "prompt": m.group(2).strip(),
        }
        if front.get("tools"):
            entry["tools"] = [t.strip() for t in front["tools"].split(",") if t.strip()]
        if front.get("model"):
            entry["model"] = front["model"]
        agents[front["name"]] = entry
    return agents


def main(argv: list[str]) -> int:
    """Write the JSON file named by the first argument."""
    Path(argv[1]).write_text(json.dumps(build([Path(p) for p in argv[2:]])), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
