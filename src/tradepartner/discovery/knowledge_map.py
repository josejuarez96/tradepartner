"""Render current discovery knowledge from the verified, append-only findings register."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from tradepartner.config import DISCOVERY_DOMAINS, DISCOVERY_VALUE_DIMENSIONS
from tradepartner.discovery import records

SEED = Path(__file__).with_name("knowledge_seed.json")


def seed() -> dict[str, Any]:
    """Load the checked-in subject mapping and open questions."""
    return cast(dict[str, Any], json.loads(SEED.read_text(encoding="utf-8")))


def metadata(rows: list[dict[str, object]], finding_id: str) -> dict[str, Any]:
    """Read finding metadata with subsequent backfill rows applied."""
    return cast(dict[str, Any], records.metadata_for(rows, finding_id))


def backfill(path: Path, mapping: dict[str, dict[str, object]], now: datetime) -> int:
    """Append each mapped finding's annotations once; preserve original hashes.

    The already-annotated test runs under the append's lock (`once`), so two overlapping
    backfills cannot both write. A finding not in the register is skipped.
    """
    ids = {str(r["id"]) for r in records.verified_rows(path) if r.get("row") == "finding"}
    count = 0
    for finding_id, fields in mapping.items():
        if finding_id not in ids:
            continue
        try:
            records.append_metadata(path, finding_id, fields, now, once=True)
        except records.AlreadyAnnotated:
            continue
        count += 1
    return count


def backfill_rechecks(path: Path, replacements: dict[str, dict[str, str]], now: datetime) -> int:
    """Append each known supersession or recheck link once both finding ids exist.

    `replacements` maps an old id to `{"by": new id, "event": "superseded_by" |
    "rechecked_by", "reason": ...}`. The already-linked test runs under the append's lock.
    """
    ids = {str(r["id"]) for r in records.verified_rows(path) if r.get("row") == "finding"}
    count = 0
    for old, link in replacements.items():
        new = link["by"]
        if old not in ids or new not in ids:
            continue
        try:
            records.append_status(path, old, link["event"], link["reason"], now, replacement=new)
        except records.AlreadySuperseded:
            continue
        count += 1
    return count


def render(rows: list[dict[str, object]], *, gaps: bool = False) -> str:
    """Render the current map, retaining the register's exact statement text."""
    definitions = seed()
    lines = [
        "# Discovery knowledge map",
        "",
        "Exploratory findings; statements are copied from the register.",
        "",
    ]
    findings = [r for r in rows if r.get("row") == "finding"]
    for domain, subjects in DISCOVERY_DOMAINS.items():
        lines.extend([f"## {domain}", ""])
        domain_ids: set[str] = set()
        for subject in subjects:
            matched = [
                r
                for r in findings
                if subject in metadata(rows, str(r["id"])).get("topics", [])
                and records.derive_status(rows, str(r["id"])) != "superseded"
            ]
            domain_ids.update(str(r["id"]) for r in matched)
            lines.extend([f"### {subject.replace('_', ' ').title()}", ""])
            if not matched:
                lines.extend(["0 findings. Coverage: empty.", ""])
            for row in matched:
                finding_id = str(row["id"])
                meta = metadata(rows, finding_id)
                status = records.derive_status(rows, finding_id)
                if status == "lead" and meta.get("strength") == "weak":
                    status = "weak"
                values = meta.get("value")
                value_text = (
                    ", ".join(
                        f"{v}: {values.get(v, 'untested')}" for v in DISCOVERY_VALUE_DIMENSIONS
                    )
                    if isinstance(values, dict) and values
                    else "not recorded"
                )
                lines.extend(
                    [
                        f"- **{finding_id} [{status}]** {row['statement']}",
                        f"  - Population: {meta.get('population') or 'unknown'}; "
                        f"method: {meta.get('method') or 'unknown'}; "
                        f"market state: {meta.get('market_state') or 'unknown'}.",
                        f"  - Value: {value_text}.",
                    ]
                )
                for note in meta.get("uncertain", []) or []:
                    lines.append(f"  - Uncertain: {note}.")
                for explanation in meta.get("explanations", []):
                    if isinstance(explanation, dict) and explanation.get("distinguishing_test"):
                        lines.append(
                            f"  - Explanation ({explanation.get('status', 'untested')}): "
                            f"{explanation.get('text')}; "
                            f"test: {explanation['distinguishing_test']}."
                        )
                lines.append("")
        covered_subjects = sum(
            any(
                subject in metadata(rows, str(r["id"])).get("topics", [])
                and records.derive_status(rows, str(r["id"])) != "superseded"
                for r in findings
            )
            for subject in subjects
        )
        lines.extend(
            [
                f"Coverage: {len(domain_ids)} finding(s) across "
                f"{covered_subjects}/{len(subjects)} subjects.",
                "",
            ]
        )
    hidden = [
        f"{r['id']} (by {records.replacement_of(rows, str(r['id']))})"
        for r in findings
        if records.derive_status(rows, str(r["id"])) == "superseded"
    ]
    if hidden:
        lines.extend(["Superseded, not shown: " + ", ".join(hidden) + ".", ""])
    lines.extend(["## Subject links", ""])
    for link in definitions.get("links", []):
        if isinstance(link, dict):
            current = [
                finding_id
                for finding_id in link.get("findings", [])
                if any(str(r["id"]) == finding_id for r in findings)
                and records.derive_status(rows, finding_id) != "superseded"
            ]
            if current:
                lines.append(f"- {link['from']} → {link['to']} ({', '.join(current)})")
    lines.append("")
    if gaps:
        lines.extend(["## Open questions and Untested explanations", ""])
        for q in definitions.get("questions", []):
            if isinstance(q, dict):
                answers = [
                    r.get("question_resolution")
                    for r in findings
                    if r.get("question_id") == q["id"] and r.get("question_resolution") is not None
                ]
                if answers and answers[-1] == "resolved":
                    continue
                lines.append(f"- {q['id']}: {q['text']}")
        for row in findings:
            meta = metadata(rows, str(row["id"]))
            for explanation in meta.get("explanations", []):
                if (
                    isinstance(explanation, dict)
                    and explanation.get("status") == "untested"
                    and explanation.get("distinguishing_test")
                ):
                    lines.append(
                        f"- {row['id']}: {explanation['text']} — "
                        f"test: {explanation['distinguishing_test']}"
                    )
    return "\n".join(lines).rstrip() + "\n"
