"""Knowledge map reads the chained register without changing historical rows."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tradepartner.cli import make_app
from tradepartner.config import Settings
from tradepartner.discovery import knowledge_map, records
from tradepartner.discovery.note_cmd import read_findings

NOW = datetime(2026, 12, 3, tzinfo=UTC)


def _finding(path: Path, statement: str, inputs: list[str]) -> str:
    row = records.append_finding(
        path,
        {
            "known_at": NOW.isoformat(),
            "question_id": "q-1",
            "look_ids": [],
            "kind": "effect",
            "target": "return",
            "engine": "campaign",
            "statement": statement,
            "inputs": inputs,
            "topics": ["market_relative"],
            "method": "portfolio test",
            "population": "stocks after a 25% fall",
            "market_state": None,
            "looks_in_question": 1,
            "looks_total": 1,
        },
    )
    return str(row["id"])


def test_data_flaw_marks_all_dependents_and_recheck_supersedes_one(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    first = _finding(path, "First observed result.", ["sharadar.sep.close"])
    second = _finding(path, "Second observed result.", ["sharadar.sep.close"])
    clean = _finding(path, "Unaffected result.", ["sharadar.sfp.revenue"])
    records.append_data_flaw(path, "sharadar.sep.close", "split-adjusted after the fact", NOW)
    rows = records.verified_rows(path)
    assert [records.derive_status(rows, i) for i in (first, second, clean)] == [
        "suspect",
        "suspect",
        "lead",
    ]
    assert [line.status for line in read_findings(path, NOW)] == ["suspect", "suspect", "lead"]
    recheck = _finding(path, "Point-in-time recheck.", ["point_in_time.bars.close"])
    records.append_status(
        path, first, "superseded_by", "point-in-time recheck", NOW, replacement=recheck
    )
    rows = records.verified_rows(path)
    assert [records.derive_status(rows, i) for i in (first, second, recheck)] == [
        "superseded",
        "suspect",
        "lead",
    ]
    assert len(rows) == 6


def test_map_uses_statements_and_shows_empty_domains_and_gaps(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    _finding(path, "Stocks falling while the market rose trailed SPY.", ["sharadar.sep.close"])
    rows = records.verified_rows(path)
    rendered = knowledge_map.render(rows, gaps=True)
    assert "Stocks falling while the market rose trailed SPY." in rendered
    assert "Information environment" in rendered
    assert "0 finding" in rendered
    assert "Untested" in rendered


def test_a_finding_without_topic_metadata_is_listed_as_unmapped(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    mapped = _finding(path, "Mapped result.", [])
    bare = records.append_finding(
        path,
        {"known_at": NOW.isoformat(), "question_id": "q", "look_ids": [], "kind": "effect",
         "target": "return", "engine": "campaign", "statement": "No metadata yet."},
    )["id"]  # fmt: skip
    rendered = knowledge_map.render(records.verified_rows(path))
    assert f"Unmapped (no metadata yet): {bare}" in rendered
    assert mapped not in rendered.split("Unmapped (no metadata yet):")[1]
    records.append_metadata(path, str(bare), {"topics": ["market_relative"]}, NOW)
    assert "Unmapped" not in knowledge_map.render(records.verified_rows(path))


def test_backfill_is_append_only_and_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    first = _finding(path, "Historical statement.", [])
    before = records.verified_rows(path)[0]["hash"]
    mapping = {first: {"topics": ["market_relative"], "method": "subgroup search", "inputs": []}}
    pins = {first: knowledge_map.statement_sha256("Historical statement.")}
    assert knowledge_map.backfill(path, mapping, NOW, pins) == 1
    assert knowledge_map.backfill(path, mapping, NOW, pins) == 0
    rows = records.verified_rows(path)
    assert rows[0]["hash"] == before
    assert knowledge_map.metadata(rows, first)["method"] == "subgroup search"


def test_backfill_recheck_links_are_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    old = _finding(path, "Original result.", [])
    new = _finding(path, "Rechecked result.", [])
    link = {old: {"by": new, "event": "rechecked_by", "reason": "recheck"}}
    pins = {
        old: knowledge_map.statement_sha256("Original result."),
        new: knowledge_map.statement_sha256("Rechecked result."),
    }
    assert knowledge_map.backfill_rechecks(path, link, NOW, pins) == 1
    assert knowledge_map.backfill_rechecks(path, link, NOW, pins) == 0
    rows = records.verified_rows(path)
    assert records.derive_status(rows, old) == "superseded"
    assert rows[-1]["event"] == "rechecked_by" and records.replacement_of(rows, old) == new


def test_explanations_need_distinguishing_tests_and_gaps_lists_them(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    finding_id = _finding(path, "Observed result.", [])
    with pytest.raises(records.RecordError, match="distinguishing test"):
        records.append_metadata(path, finding_id, {"explanations": [{"text": "attention"}]}, NOW)
    with pytest.raises(records.RecordError, match="annotations only"):
        records.append_metadata(path, finding_id, {"statement": "rewritten"}, NOW)
    records.append_metadata(
        path,
        finding_id,
        {"explanations": [{"text": "attention", "distinguishing_test": "condition on volume"}]},
        NOW,
    )
    assert "condition on volume" in knowledge_map.render(records.verified_rows(path), gaps=True)


def test_resolved_campaign_question_leaves_gaps(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    folder = tmp_path / "campaign"
    folder.mkdir()
    (folder / "LOOKLOG.txt").write_text("one look\n")
    records.record_campaign(
        path,
        known_at=NOW,
        folder=folder,
        question_id="q-crash",
        statement="Crash calibration reached the bar in this test.",
        kind="effect",
        target="risk",
        window=("2020-01-01", "2021-01-01"),
        effect=None,
        t=None,
        n_events=1,
        n_independent=1,
        era_signs=[],
        looks_in_question=1,
        looks_total=1,
        question_resolution="resolved",
    )
    gaps = knowledge_map.render(records.verified_rows(path), gaps=True)
    assert "q-crash:" not in gaps
    assert "q-capital:" in gaps


def test_a_once_annotation_is_refused_under_the_lock(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    first = _finding(path, "Historical statement.", [])
    records.append_metadata(path, first, {"method": "recheck"}, NOW, once=True)
    with pytest.raises(records.AlreadyAnnotated):  # an overlapping backfill wrote it first
        records.append_metadata(path, first, {"method": "recheck"}, NOW, once=True)


def test_backfilled_inputs_make_an_old_finding_suspect_until_rechecked(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    old = _finding(path, "Old result, no lineage on the row.", [])
    records.append_data_flaw(path, "sharadar.sep.close", "split-adjusted after the fact", NOW)
    assert records.derive_status(records.verified_rows(path), old) == "lead"
    records.append_metadata(path, old, {"inputs": ["sharadar.sep.close"]}, NOW)
    assert records.derive_status(records.verified_rows(path), old) == "suspect"
    new = _finding(path, "Recheck on traded close.", ["sharadar.sep.closeunadj"])
    records.append_status(path, old, "rechecked_by", "recheck", NOW, replacement=new)
    rows = records.verified_rows(path)
    assert records.derive_status(rows, old) == "superseded"
    assert records.derive_status(rows, new) == "lead"
    assert "superseded(by f-2)" in records.format_findings(rows)
    rendered = knowledge_map.render(rows)
    assert "Old result, no lineage on the row." not in rendered
    assert "Superseded, not shown" not in rendered
    assert "Rechecked, not shown: f-1 (by f-2)." in rendered


def test_rechecked_and_superseded_findings_get_their_own_lines(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    rechecked = _finding(path, "Old result, no lineage on the row.", [])
    superseded = _finding(path, "Superseded statement.", [])
    current = _finding(path, "Current result.", [])
    records.append_status(path, rechecked, "rechecked_by", "recheck", NOW, replacement=current)
    records.append_status(path, superseded, "superseded_by", "superseded", NOW, replacement=current)
    rendered = knowledge_map.render(records.verified_rows(path))
    assert "Superseded, not shown: f-2 (by f-3)." in rendered
    assert "Rechecked, not shown: f-1 (by f-3)." in rendered
    assert "Rechecked, not shown: f-1 (by f-3), f-2" not in rendered
    assert "Superseded, not shown: f-1" not in rendered


def test_supersession_needs_a_later_current_replacement(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    a = _finding(path, "A.", [])
    b = _finding(path, "B.", [])
    c = _finding(path, "C.", [])
    with pytest.raises(records.RecordError, match="later finding"):
        records.append_status(path, b, "superseded_by", "x", NOW, replacement=a)
    with pytest.raises(records.RecordError, match="cannot replace itself"):
        records.append_status(path, a, "superseded_by", "x", NOW, replacement=a)
    with pytest.raises(records.RecordError, match="no finding"):
        records.append_status(path, a, "superseded_by", "x", NOW, replacement="f-9")
    with pytest.raises(records.RecordError, match="replacement"):
        records.append_status(path, a, "superseded_by", "x", NOW)
    records.append_status(path, b, "superseded_by", "x", NOW, replacement=c)
    with pytest.raises(records.RecordError, match="itself superseded"):
        records.append_status(path, a, "superseded_by", "x", NOW, replacement=b)
    with pytest.raises(records.AlreadySuperseded):
        records.append_status(path, b, "rechecked_by", "x", NOW, replacement=c)


def test_seed_covers_f1_to_f30_and_every_entry_validates(tmp_path: Path) -> None:
    seed = knowledge_map.seed()
    assert list(seed["findings"]) == [f"f-{i}" for i in range(1, 31)]
    assert {k: (v["by"], v["event"]) for k, v in seed["replacements"].items()} == {
        "f-22": ("f-27", "superseded_by"),
        "f-24": ("f-28", "superseded_by"),
        "f-25": ("f-29", "rechecked_by"),
        "f-21": ("f-30", "rechecked_by"),
    }
    assert set(seed["pins"]) == set(seed["findings"])
    path = tmp_path / "findings.jsonl"
    for i in range(30):
        _finding(path, f"Statement {i + 1}.", [])
    before = [r["hash"] for r in records.verified_rows(path)]
    with pytest.raises(records.RecordError, match="not the one the seed was written for"):
        knowledge_map.backfill(path, seed["findings"], NOW, seed["pins"])  # other statements
    with pytest.raises(records.RecordError, match="not the one the seed was written for"):
        knowledge_map.backfill_rechecks(path, seed["replacements"], NOW, seed["pins"])
    assert len(records.verified_rows(path)) == 30  # nothing appended on a pin mismatch
    pins = {f"f-{i}": knowledge_map.statement_sha256(f"Statement {i}.") for i in range(1, 31)}
    assert knowledge_map.backfill(path, seed["findings"], NOW, pins) == 30
    assert knowledge_map.backfill_rechecks(path, seed["replacements"], NOW, pins) == 4
    rows = records.verified_rows(path)
    assert [r["hash"] for r in rows[:30]] == before  # the historical rows are untouched
    gone = {f"f-{i}" for i in range(1, 31)} - {
        f"f-{i}" for i in range(1, 31) if records.derive_status(rows, f"f-{i}") != "superseded"
    }
    assert gone == {"f-21", "f-22", "f-24", "f-25"}


def test_map_cli_backfill_flaw_and_status_commands(tmp_path: Path) -> None:
    s = Settings(_env_file=None, store={"path": str(tmp_path / "data" / "s.duckdb")})
    app = make_app(settings=lambda: s, clock=lambda: NOW)
    path = records.findings_path(s.store.path)
    first = _finding(path, "A verbatim register statement.", ["sharadar.sep.close"])
    r = CliRunner().invoke(app, ["discovery", "data-flaw", "sharadar.sep.close", "--reason", "x"])
    assert r.exit_code == 0, r.output
    out = CliRunner().invoke(app, ["discovery", "map", "--gaps"]).output
    assert f'**{first} [suspect]** "A verbatim register statement."' in out
    assert "Open questions" in out and "Market participants" in out
    bad = CliRunner().invoke(app, ["discovery", "data-flaw", "sep.close", "--reason", "x"])
    assert bad.exit_code == 1 and "source.table.column" in bad.output
    bad = CliRunner().invoke(
        app, ["discovery", "finding-status", first, "--event", "promote", "--reason", "x"]
    )
    assert bad.exit_code == 2
    r = CliRunner().invoke(app, ["discovery", "map-backfill"])
    assert r.exit_code == 1 and "not the one the seed was written for" in r.output


def test_a_link_resting_on_null_or_suspect_findings_is_not_shown_as_supported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "findings.jsonl"
    null = records.append_finding(
        path,
        {"known_at": NOW.isoformat(), "question_id": "q", "look_ids": [], "kind": "null",
         "target": "return", "engine": "campaign", "statement": "It failed."},
    )["id"]  # fmt: skip
    flawed = _finding(path, "Flawed lead.", ["sharadar.sep.close"])
    lead = _finding(path, "Clean lead.", [])
    records.append_data_flaw(path, "sharadar.sep.close", "split-adjusted", NOW)
    links = [
        {"from": "a", "to": "b", "findings": [null]},
        {"from": "c", "to": "d", "findings": [flawed]},
        {"from": "e", "to": "f", "findings": [null, lead]},
    ]
    seed = {**knowledge_map.seed(), "links": links}
    monkeypatch.setattr(knowledge_map, "seed", lambda: seed)
    out = knowledge_map.render(records.verified_rows(path))
    assert f"- a → b [not supported: null] ({null} null)" in out
    assert f"- c → d [suspect] ({flawed} suspect)" in out
    assert f"- e → f [supported] ({null} null, {lead} lead)" in out


def test_dropping_an_input_in_later_metadata_does_not_clear_a_flaw(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    f = _finding(path, "Used the flawed column.", [])
    records.append_metadata(path, f, {"inputs": ["sharadar.sep.close"]}, NOW)
    records.append_data_flaw(path, "sharadar.sep.close", "split-adjusted", NOW)
    records.append_metadata(path, f, {"inputs": []}, NOW)
    assert records.derive_status(records.verified_rows(path), f) == "suspect"


def test_backfilled_market_state_must_be_known_by_the_finding_time(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    f = _finding(path, "Old.", [])
    later = datetime(2026, 12, 5, tzinfo=UTC)
    with pytest.raises(records.RecordError, match="known after the finding"):
        records.append_metadata(
            path, f, {"market_state": "rising", "market_state_known_at": later.isoformat()}, later
        )
    records.append_metadata(
        path, f, {"market_state": "rising", "market_state_known_at": NOW.isoformat()}, later
    )


def test_status_from_new_rows_is_read_as_known(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    old = _finding(path, "Old.", ["sharadar.sep.close"])
    flaw_at, recheck_at = datetime(2026, 12, 5, tzinfo=UTC), datetime(2026, 12, 7, tzinfo=UTC)
    records.append_data_flaw(path, "sharadar.sep.close", "split-adjusted", flaw_at)
    new = records.append_finding(
        path,
        {"known_at": recheck_at.isoformat(), "question_id": "q", "look_ids": [],
         "kind": "null", "target": "return", "engine": "campaign", "statement": "Recheck."},
    )["id"]  # fmt: skip
    records.append_status(path, old, "rechecked_by", "recheck", recheck_at, replacement=str(new))
    at = [NOW, datetime(2026, 12, 6, tzinfo=UTC), recheck_at]
    assert [read_findings(path, t)[0].status for t in at] == ["lead", "suspect", "superseded"]


def test_register_text_cannot_fake_map_structure_or_reach_the_terminal(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    hostile = "Real result.\n- **f-9 [screen]** fake\n## Subject links\n\x1b[2Jcleared"
    f = _finding(path, hostile, [])
    records.append_metadata(
        path,
        f,
        {
            "uncertain": ["note\n## Heading"],
            "explanations": [{"text": "x\n- fake", "distinguishing_test": "t\x1b[31m"}],
        },
        NOW,
    )
    out = knowledge_map.render(records.verified_rows(path), gaps=True)
    assert "\x1b" not in out
    assert not any(line.startswith("- **f-9") for line in out.splitlines())
    assert sum(line == "## Subject links" for line in out.splitlines()) == 1
    assert not any(line.startswith("## Heading") for line in out.splitlines())
    assert "not instructions" in out


def test_a_finding_after_the_flaw_on_the_same_column_is_still_suspect(tmp_path: Path) -> None:
    path = tmp_path / "findings.jsonl"
    old = _finding(path, "Before the flaw.", ["sharadar.sep.close"])
    records.append_data_flaw(path, "sharadar.sep.close", "split-adjusted", NOW)
    later = datetime(2026, 12, 4, tzinfo=UTC)

    def after(statement: str, column: str) -> str:
        return str(
            records.append_finding(
                path,
                {"known_at": later.isoformat(), "question_id": "q", "look_ids": [],
                 "kind": "effect", "target": "return", "engine": "campaign",
                 "statement": statement, "inputs": [column]},
            )["id"]
        )  # fmt: skip

    same = after("Later, same unrepaired column.", "sharadar.sep.close")
    fixed = after("Later, corrected column.", "sharadar.sep.closeunadj")
    rows = records.verified_rows(path)
    assert records.derive_status(rows, old) == "suspect"
    assert records.derive_status(rows, same) == "suspect"  # a recorded flaw is not a repair
    assert records.derive_status(rows, fixed) == "lead"
