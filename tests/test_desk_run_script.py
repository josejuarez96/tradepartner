"""desk_run.sh: `--book` detection survives pipefail; the agents JSON builds from the real files."""

from __future__ import annotations

import csv
import io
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


def test_untraded_records_use_analyst_forecasts_without_changing_final(tmp_path: Path) -> None:
    from tradepartner.picks.desk_records import untraded_file

    draft = tmp_path / "draft.csv"
    draft.write_text(
        "list_date: 2026-12-04\nmodel: m\nprompt_version: a\n"
        "ticker,weight,reason,probability,horizon,comparison\n"
        "AAA,0.05,picked,0.7,3,SPY\nCCC,0.05,cut,0.4,3,SPY\n"
    )
    final = tmp_path / "final.csv"
    final.write_text(
        "list_date: 2026-12-04\nmodel: m\nprompt_version: a+s\n"
        "ticker,weight,reason\nAAA,0.05,picked\n"
    )
    notes = "=== REVIEWED ===\nticker,status,probability,horizon,comparison,reason\n"
    notes += "AAA,pick,0.7,3,SPY,picked\nBBB,pass,0.3,2,SPY,passed\n"
    notes += "DDD,reject,,,,no basis\nCCC,pick,0.4,3,SPY,cut\n=== END REVIEWED ===\n"
    text = untraded_file(draft.read_text(), final.read_text(), notes, "slow")
    lines = text.splitlines()
    body = list(csv.DictReader(io.StringIO("\n".join(lines[4:]))))
    assert {r["ticker"]: (r["source"], r["probability"]) for r in body} == {
        "BBB": ("analyst_pass", "0.3"),
        "CCC": ("skeptic_cut", "0.4"),
        "DDD": ("candidate", ""),
    }
    assert final.read_text().endswith("AAA,0.05,picked\n")


def test_under_minimum_journal_uses_stated_stop_reason() -> None:
    from tradepartner.picks.desk_records import stop_reason

    assert stop_reason("Notes\nStop reason: filings too stale\n") == "filings too stale"
    assert stop_reason("Notes without reason") is None


def test_under_minimum_management_journal_records_reason_once(tmp_path: Path) -> None:
    from tradepartner.picks import journal
    from tradepartner.picks.desk_records import journal_under_minimum

    assert journal_under_minimum(tmp_path, "slow", "desk-1", "Stop reason: stale filings", 4, 15)
    assert not journal_under_minimum(
        tmp_path, "slow", "desk-1", "Stop reason: stale filings", 4, 15
    )
    rows = journal.rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["code"] == journal.REFUSED_LIST
    assert rows[0]["reason"] == "stale filings"


def test_cut_uses_draft_probability_even_if_notes_disagree() -> None:
    import pytest

    from tradepartner.picks.desk_records import untraded_file

    draft = (
        "list_date: 2026-12-04\nmodel: m\nprompt_version: a\n"
        "ticker,weight,reason,probability,horizon,comparison\nAAA,0.05,x,0.8,3,SPY\n"
    )
    final = "list_date: 2026-12-04\nmodel: m\nprompt_version: a+s\nticker,weight,reason\n"
    notes = (
        "=== REVIEWED ===\nticker,status,probability,horizon,comparison,reason\n"
        "AAA,pick,0.2,3,SPY,x\n=== END REVIEWED ==="
    )
    with pytest.raises(ValueError, match="draft forecast disagrees"):
        untraded_file(draft, final, notes, "slow")


def test_review_block_refuses_duplicate_tickers() -> None:
    import pytest

    from tradepartner.picks.desk_records import untraded_file

    draft = "list_date: 2026-12-04\nmodel: m\nprompt_version: a\nticker,weight,reason\n"
    final = draft
    notes = (
        "=== REVIEWED ===\nticker,status,probability,horizon,comparison,reason\n"
        "BBB,reject,,,,x\nBBB,reject,,,,x\n=== END REVIEWED ==="
    )
    with pytest.raises(ValueError, match="duplicate reviewed ticker"):
        untraded_file(draft, final, notes, "slow")


def test_runner_records_untraded_before_dry_run() -> None:
    script = SCRIPT.read_text()
    assert script.index(
        'uv run tradepartner picks predict "${BOOKFLAG[@]}" --file "$UNTRADED"'
    ) < script.index('echo "4/4 dry run')
    assert "f\"Analyst stated reason: {reason or 'not stated'}" in script


def _stamp(tmp_path: Path, draft: str, skeptic: str, book: str = "slow") -> str:
    """Run the script's own stamp step (the heredoc that writes the final list)."""
    import sys

    lines = SCRIPT.read_text().splitlines()
    i = next(
        n for n, ln in enumerate(lines) if ln.startswith('python3 -I - "$WORK/$P.skeptic.csv"')
    )
    j = next(n for n in range(i + 1, len(lines)) if lines[n] == "PY")
    code = "\n".join(lines[i + 1 : j])
    (tmp_path / "skeptic.csv").write_text(skeptic)
    (tmp_path / "draft.csv").write_text(draft)
    (tmp_path / "pack.csv").write_text("ticker,x\nAAA,1\nBBB,1\nCCC,1\n")
    final = tmp_path / "final.csv"
    args = ["skeptic.csv", "draft.csv", "pack.csv", "final.csv", "2026-12-04", "m", "a+s"]
    subprocess.run(
        [sys.executable, "-I", "-c", code, *args, "20", "0.05", book, "desk-1"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    return final.read_text()


DRAFT_HEAD = "list_date: 2026-12-04\nmodel: m\nprompt_version: a\n"
SKEPTIC = "ticker,weight,reason\nAAA,0.05,x\nBBB,0.05,y\n"


def _orders(final: str) -> list[tuple[str, str, str]]:
    lines = final.splitlines()
    i = next(n for n, ln in enumerate(lines) if ln.startswith("ticker,weight,reason"))
    return [(r[0], r[1], r[2]) for r in csv.reader(io.StringIO("\n".join(lines[i + 1 :])))]


def test_forecasts_ride_on_the_final_without_changing_names_weights_or_reasons(
    tmp_path: Path,
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    plain = _stamp(
        tmp_path / "a",
        DRAFT_HEAD + 'ticker,weight,reason\nAAA,0.05,"r1"\nBBB,0.05,"r2"\nCCC,0.05,"r3"\n',
        SKEPTIC,
    )
    rich = _stamp(
        tmp_path / "b",
        DRAFT_HEAD + "ticker,weight,reason,probability,horizon,comparison\n"
        'AAA,0.05,"r1",0.7,5,SPY\nBBB,0.05,"r2",0.6,10,SPY\nCCC,0.05,"r3",0.4,5,SPY\n',
        SKEPTIC,
    )
    assert _orders(plain) == _orders(rich) == [("AAA", "0.05", "r1"), ("BBB", "0.05", "r2")]
    assert "ticker,weight,reason,probability,horizon,comparison\nAAA,0.05,r1,0.7,5,SPY" in rich
    assert "run_id: desk-1" in rich


def test_a_bad_or_shifted_forecast_falls_back_to_the_plain_list(tmp_path: Path) -> None:
    for n, body in enumerate(
        [
            'AAA,0.05,"r1",1.5,5,SPY\nBBB,0.05,"r2",0.6,5,SPY\n',  # probability out of range
            'AAA,0.05,"r1",0.7,5,sector\nBBB,0.05,"r2",0.6,5,SPY\n',  # not SPY
            'AAA,0.05,"r1",0.7,,SPY\nBBB,0.05,"r2",0.6,5,SPY\n',  # no horizon
            "AAA,0.05,r1, more,0.7,5,SPY\nBBB,0.05,r2,0.6,5,SPY\n",  # unquoted comma
        ]
    ):
        d = tmp_path / str(n)
        d.mkdir()
        final = _stamp(
            d, DRAFT_HEAD + "ticker,weight,reason,probability,horizon,comparison\n" + body, SKEPTIC
        )
        rows = final.splitlines()
        assert "ticker,weight,reason" in rows and not any("probability" in r for r in rows)
        assert [o[:2] for o in _orders(final)] == [("AAA", "0.05"), ("BBB", "0.05")]


def test_untraded_step_never_stops_the_list() -> None:
    script = SCRIPT.read_text()
    assert 'if ! uv run python - "$DRAFT" "$FINAL"' in script
    assert (
        'elif ! uv run tradepartner picks predict "${BOOKFLAG[@]}" --file "$UNTRADED"; then'
        in script
    )
    assert 'echo "Untraded forecasts: $UNTRADED_NOTE"' in script


def test_cut_keeps_draft_side_and_a_cut_without_forecast_is_a_candidate() -> None:
    from tradepartner.picks.desk_records import untraded_file

    draft = (
        DRAFT_HEAD + "ticker,weight,reason,probability,horizon,comparison\n"
        "AAA,0.05,keep,0.7,1,SPY\nBBB,-0.05,short cut,0.6,1,SPY\n"
    )
    final = DRAFT_HEAD + "ticker,weight,reason\nAAA,0.05,keep\n"
    text = untraded_file(draft, final, "no review block", "fast")
    body = list(csv.DictReader(io.StringIO(text.split("data_use: own\n", 1)[1])))
    assert [(r["ticker"], r["source"], r["direction"]) for r in body] == [
        ("BBB", "skeptic_cut", "short")
    ]
    plain = DRAFT_HEAD + "ticker,weight,reason\nAAA,0.05,keep\nBBB,0.05,cut\n"
    text = untraded_file(plain, final, "no review block", "slow")
    body = list(csv.DictReader(io.StringIO(text.split("data_use: own\n", 1)[1])))
    assert [(r["ticker"], r["source"], r["probability"]) for r in body] == [
        ("BBB", "candidate", "")
    ]


def test_review_numbers_compare_as_numbers() -> None:
    from tradepartner.picks.desk_records import untraded_file

    draft = (
        DRAFT_HEAD + "ticker,weight,reason,probability,horizon,comparison\n"
        "AAA,0.05,keep,0.7,3,SPY\n"
    )
    final = DRAFT_HEAD + "ticker,weight,reason\nAAA,0.05,keep\n"
    notes = (
        "=== REVIEWED ===\nticker,status,probability,horizon,comparison,reason\n"
        "AAA,pick,0.70,3,SPY,keep\nBBB,pass,0.4,3,SPY,meh\n=== END REVIEWED ===\n"
    )
    text = untraded_file(draft, final, notes, "slow")
    assert "BBB,0,meh,0.4,analyst_pass,3,SPY,long" in text


def test_a_side_the_skeptic_flipped_drops_the_forecasts(tmp_path: Path) -> None:
    draft = (
        DRAFT_HEAD + "ticker,weight,reason,probability,horizon,comparison\n"
        'AAA,0.05,"r1",0.7,1,SPY\nBBB,0.05,"r2",0.6,1,SPY\n'
    )
    final = _stamp(tmp_path, draft, "ticker,weight,reason\nAAA,0.05,x\nBBB,-0.05,y\n", "fast")
    assert "probability" not in final
    assert [o[:2] for o in _orders(final)] == [("AAA", "0.05"), ("BBB", "-0.05")]


def test_stamp_horizon_bound_matches_the_ledger() -> None:
    from tradepartner.picks.ledger import COMPARISONS, LedgerConfig

    script = SCRIPT.read_text()
    assert f"not (1 <= h <= {LedgerConfig().max_horizon_sessions})" in script
    assert "SPY" in COMPARISONS


def test_reviewed_reason_is_one_bounded_line() -> None:
    from tradepartner.picks.desk_records import untraded_file

    draft = (
        DRAFT_HEAD + "ticker,weight,reason,probability,horizon,comparison\n"
        "AAA,0.05,keep,0.7,3,SPY\n"
    )
    notes = (
        "=== REVIEWED ===\nticker,status,probability,horizon,comparison,reason\n"
        'AAA,pick,0.7,3,SPY,keep\nBBB,reject,,,,"line one\nline two ' + "x" * 900 + '"\n'
        "=== END REVIEWED ===\n"
    )
    text = untraded_file(draft, draft, notes, "slow")
    row = next(r for r in csv.DictReader(io.StringIO(text.split("data_use: own\n", 1)[1])))
    assert row["ticker"] == "BBB" and row["source"] == "candidate"
    assert "\n" not in row["reason"] and len(row["reason"]) <= 300


def _run_failing(
    tmp_path: Path, alert_rc: int = 0, model: str | None = "m"
) -> tuple[int, list[str]]:
    """Run the real script with fake `claude`, `git` and `uv`; `uv run tradepartner picks pack
    --help` fails, so the run stops early with exit 1. Returns (exit code, uv calls)."""
    fake = tmp_path / "bin"
    fake.mkdir()
    log = tmp_path / "uv.log"
    (fake / "claude").write_text("#!/bin/bash\nexit 0\n")
    (fake / "git").write_text(f"#!/bin/bash\necho {tmp_path}\n")
    (fake / "uv").write_text(
        f'#!/bin/bash\necho "$*" >> {log}\n'
        f'if [[ "$*" == *"discovery alert"* ]]; then exit {alert_rc}; fi\n'
        "exit 1\n"
    )
    for f in fake.iterdir():
        f.chmod(0o755)
    out = subprocess.run(
        ["bash", str(SCRIPT), "--book", "fast", "--date", "2026-12-04"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            "PATH": f"{fake}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            **({"DESK_MODEL": model} if model else {}),
        },
    )
    return out.returncode, log.read_text().splitlines() if log.exists() else []


def test_a_failed_run_raises_one_alert_and_keeps_its_exit_code(tmp_path: Path) -> None:
    """#3940: a failing desk run (here before the archive) calls `discovery alert desk`."""
    code, calls = _run_failing(tmp_path)
    assert code == 1
    alerts = [c for c in calls if c.startswith("run tradepartner discovery alert desk")]
    assert len(alerts) == 1, calls
    assert "--book fast" in alerts[0] and "exited 1" in alerts[0]


def test_an_alert_that_cannot_be_delivered_never_changes_the_exit_code(tmp_path: Path) -> None:
    code, calls = _run_failing(tmp_path, alert_rc=1)
    assert code == 1 and any("discovery alert desk" in c for c in calls)


def test_the_archive_trap_alerts_too() -> None:
    """The EXIT trap the archive installs replaces the first one, so it must alert itself."""
    text = SCRIPT.read_text()
    body = text[text.index("seal_archive() {") : text.index("trap seal_archive EXIT")]
    assert 'alert_failed "$rc"\n  exit "$rc"' in body


def test_a_scheduled_run_without_desk_model_alerts_too(tmp_path: Path) -> None:
    code, calls = _run_failing(tmp_path, model=None)
    assert code == 1 and any(c.startswith("run tradepartner discovery alert desk") for c in calls)
