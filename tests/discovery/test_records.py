"""The findings register: chain, derived status, campaigns (#3784 PR 2)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tradepartner.cli import make_app
from tradepartner.config import Settings
from tradepartner.discovery.records import (
    RecordError,
    append_finding,
    append_status,
    derive_status,
    finding_from_look,
    record_campaign,
    target_kind,
    verified_rows,
)
from tradepartner.explore.passrule import PromotionRule

T = datetime(2026, 12, 3, 15, tzinfo=UTC)
PROMO = PromotionRule.from_config(Settings(_env_file=None).explore)


def _row(kind: str = "null", look: str = "look-1") -> dict[str, object]:
    return {
        "known_at": T.isoformat(), "question_id": "q", "look_ids": [look], "kind": kind,
        "target": "return", "statement": "s", "spec_sha256": "x", "frame_fingerprint": None,
        "engine": "explore", "window": ["2019-01-01", "2023-12-31"], "effect": 0.001,
        "same_date_effect": 0.001, "t": 1.0, "n_events": 10, "n_independent": 5,
        "era_signs": [1, 1, 1],
        "by_horizon": [{"horizon": 5, "independent": 150, "same_date_t": 2.5}],
        "intervals": [{"horizon": 5, "clusters": 30}],
        "incremental_oos": None, "residual_hotspots": [],
        "data_gaps": [], "looks_in_question": 1, "looks_total": 1, "reason": "",
        "supersedes": None,
    }  # fmt: skip


def test_chain_verifies_and_an_edit_refuses_appends(tmp_path: Path) -> None:
    p = tmp_path / "d" / "findings.jsonl"
    append_finding(p, _row())
    append_finding(p, _row("effect", "look-2"))
    assert [r["id"] for r in verified_rows(p)] == ["f-1", "f-2"]
    p.write_text(p.read_text().replace('"t": 1.0', '"t": 9.0', 1))
    with pytest.raises(RecordError, match="chain broken at row 1"):
        append_finding(p, _row(look="look-3"))
    with pytest.raises(RecordError):
        verified_rows(p)


def test_reordered_rows_refuse(tmp_path: Path) -> None:
    p = tmp_path / "findings.jsonl"
    append_finding(p, _row())
    append_finding(p, _row(look="look-2"))
    a, b = p.read_text().splitlines()
    p.write_text(b + "\n" + a + "\n")
    with pytest.raises(RecordError):
        verified_rows(p)


def test_a_look_gets_exactly_one_finding(tmp_path: Path) -> None:
    p = tmp_path / "findings.jsonl"
    append_finding(p, _row())
    with pytest.raises(RecordError, match="already has a finding"):
        append_finding(p, _row("effect"))
    assert len(verified_rows(p)) == 1


def test_findings_carry_data_use(tmp_path: Path) -> None:
    p = tmp_path / "findings.jsonl"
    assert append_finding(p, _row())["data_use"] == "own"
    assert (
        append_finding(p, {**_row(look="look-2"), "data_use": "research_only:sharadar"})["data_use"]
        == "research_only:sharadar"
    )
    with pytest.raises(RecordError, match="data_use"):
        append_finding(p, {**_row(look="look-3"), "data_use": "unknown"})


def test_finding_inherits_plan_data_use() -> None:
    plan = {
        "name": "x",
        "parameters": {"outcome": "forward_return"},
        "question_id": "q",
        "look_id": "look-1",
        "fingerprint": "abc",
        "data_use": "research_only:sharadar",
    }
    result = {
        "headline": [],
        "passed": False,
        "pass_reasons": [],
        "at": T.isoformat(),
        "window": ["2019-01-01", "2023-12-31"],
    }
    assert (
        finding_from_look(plan, result, [plan | {"kind": "plan"}])["data_use"]
        == "research_only:sharadar"
    )


def test_bad_kind_or_target_is_refused(tmp_path: Path) -> None:
    p = tmp_path / "findings.jsonl"
    with pytest.raises(RecordError):
        append_finding(p, {**_row(), "kind": "maybe"})
    with pytest.raises(RecordError):
        append_finding(p, {**_row(), "target": "vibes"})
    assert not p.exists()


def test_status_is_derived_from_rows_and_retired_is_final(tmp_path: Path) -> None:
    p = tmp_path / "findings.jsonl"
    append_finding(p, _row("null", "look-1"))
    append_finding(p, _row("effect", "look-2"))
    assert derive_status(verified_rows(p), "f-1") == "null"
    assert derive_status(verified_rows(p), "f-2") == "lead"
    with pytest.raises(RecordError, match="it is null"):
        append_status(p, "f-1", "promote", "no", T, PROMO)
    append_status(p, "f-2", "promote", "passed", T, PROMO)
    assert derive_status(verified_rows(p), "f-2") == "screen"
    append_status(p, "f-2", "retire", "loss budget", T)
    assert derive_status(verified_rows(p), "f-2") == "retired"
    with pytest.raises(RecordError):
        append_status(p, "f-2", "promote", "again", T, PROMO)
    assert not any("status" in r for r in verified_rows(p))  # no row holds a status flag


def test_promotion_needs_its_rule_and_the_bar(tmp_path: Path) -> None:
    p = tmp_path / "findings.jsonl"
    weak = {**_row("effect", "look-1"), "same_date_effect": 0.001,
            "by_horizon": [{"horizon": 5, "independent": 150, "same_date_t": 1.5}]}  # fmt: skip
    append_finding(p, weak)
    append_finding(p, _row("effect", "look-2"))
    with pytest.raises(RecordError, match=r"promotion bar.*below 2"):
        append_status(p, "f-1", "promote", "x", T, PROMO)
    with pytest.raises(RecordError, match="needs its rule"):
        append_status(p, "f-2", "promote", "x", T)
    assert derive_status(verified_rows(p), "f-1") == "lead"
    append_status(p, "f-2", "promote", "t 2.5", T, PROMO)
    assert derive_status(verified_rows(p), "f-2") == "screen"


def test_labels_map_to_finding_kinds_and_old_rows_read_as_before() -> None:
    plan = {"look_id": "look-1", "question_id": "q", "name": "n", "fingerprint": "fp",
            "parameters": {"outcome": "excess_spy"}, "prompted_by": "look-0",
            "expected_sign": "+"}  # fmt: skip
    head = {"horizon": 5, "events": 50, "independent": 40, "diff": 0.1, "same_date_diff": 0.2,
            "same_date_t": 2.0, "era_diffs": [0.1, 0.1, 0.1]}  # fmt: skip
    base = {"at": T.isoformat(), "window": ["a", "b"], "headline": [head]}
    plans = [{**plan, "kind": "plan"}]
    kinds = {}
    for label in ("interesting", "nothing seen", "too few independent events"):
        row = finding_from_look(plan, {**base, "label": label, "intervals": []}, plans)
        kinds[label] = row["kind"]
        assert row["label"] == label and row["followups_in_question"] == 1
        assert row["expected_sign"] == "+"
        assert "pass" not in str(row["statement"])
    assert kinds == {"interesting": "effect", "nothing seen": "null",
                     "too few independent events": "null"}  # fmt: skip
    # a look that finished before another follow-up started keeps the counts its result saved
    saved = {**base, "label": "nothing seen", "looks_in_question": 1, "followups_in_question": 0}
    later = [{**plan, "kind": "plan"}, {**plan, "look_id": "look-2", "kind": "plan"}]
    row = finding_from_look(plan, saved, later)
    assert row["looks_in_question"] == 1 and row["followups_in_question"] == 0
    old = finding_from_look(plan, {**base, "passed": True, "pass_reasons": []}, plans)
    assert old["kind"] == "effect" and "label" not in old and "followups_in_question" not in old
    old_null = finding_from_look(plan, {**base, "passed": False, "pass_reasons": ["x"]}, plans)
    assert old_null["kind"] == "null" and "did not pass: x" in str(old_null["statement"])


def test_old_and_new_rows_share_one_register(tmp_path: Path) -> None:
    p = tmp_path / "findings.jsonl"
    append_finding(p, _row("null", "look-1"))  # a row from before the tiers: no label
    append_finding(p, {**_row("effect", "look-2"), "label": "interesting",
                       "followups_in_question": 2})  # fmt: skip
    rows = verified_rows(p)
    assert "label" not in rows[0] and rows[1]["label"] == "interesting"
    from tradepartner.discovery.records import format_findings

    text = format_findings(rows)
    assert "looks 1 of 1  s" in text and "(2 follow-ups)" in text


def test_target_kinds() -> None:
    assert target_kind("excess_spy") == "return" and target_kind("vol_change") == "risk"
    assert target_kind("business_revenue_growth") == "business"
    with pytest.raises(RecordError):
        target_kind("mystery")


def test_finding_from_look_uses_the_weakest_horizon() -> None:
    plan = {"look_id": "look-1", "question_id": "q", "name": "n", "fingerprint": "fp",
            "parameters": {"outcome": "vol_change"}}  # fmt: skip
    head = {"events": 50, "independent": 40, "diff": 0.1, "same_date_diff": 0.2,
            "era_diffs": [0.1, -0.1, float("nan")]}  # fmt: skip
    result = {"at": T.isoformat(), "window": ["a", "b"], "passed": False,
              "pass_reasons": ["h5: weak"],
              "headline": [{**head, "horizon": 5, "same_date_t": 1.0},
                           {**head, "horizon": 20, "same_date_t": 5.0}]}  # fmt: skip
    row = finding_from_look(plan, result, [plan | {"kind": "plan"}])
    assert row["kind"] == "null" and row["target"] == "risk" and row["t"] == 1.0
    assert row["era_signs"] == [1, -1, 0] and row["looks_total"] == 1
    assert len(row["by_horizon"]) == 2  # type: ignore[arg-type]


def test_record_campaign_keeps_aggregates_and_the_looklog_hash(tmp_path: Path) -> None:
    folder = tmp_path / "camp"
    folder.mkdir()
    (folder / "LOOKLOG.txt").write_text("look 1\n")
    p = tmp_path / "d" / "findings.jsonl"
    row = record_campaign(
        p, known_at=T, folder=folder, question_id="c1", statement="null", kind="null",
        target="return", window=("2019-01-01", "2023-12-31"), effect=None, t=0.4,
        n_events=300, n_independent=200, era_signs=[1, -1, 1], looks_in_question=5,
        looks_total=5,
    )  # fmt: skip
    assert row["data_use"] == "research_only:unspecified"
    assert row["engine"] == "campaign" and row["look_ids"] == []
    assert row["campaign"] == {  # type: ignore[comparison-overlap]
        "folder": str(folder.resolve()),
        "looklog_sha256": hashlib.sha256(b"look 1\n").hexdigest(),
    }
    assert verified_rows(p)[0]["hash"] == row["hash"]
    with pytest.raises(RecordError, match="LOOKLOG"):
        record_campaign(
            p, known_at=T, folder=tmp_path, question_id="c", statement="s", kind="null",
            target="return", window=("2019-01-01", "2023-12-31"), effect=None, t=None, n_events=1,
            n_independent=1, era_signs=[], looks_in_question=1, looks_total=1,
        )  # fmt: skip


def test_record_campaign_cli(tmp_path: Path) -> None:
    folder = tmp_path / "camp"
    folder.mkdir()
    (folder / "LOOKLOG.txt").write_text("x")
    s = Settings(_env_file=None, store={"path": str(tmp_path / "data" / "s.duckdb")})
    app = make_app(settings=lambda: s, clock=lambda: T)
    args = ["discovery", "record-campaign", str(folder), "--question-id", "c1",
            "--statement", "s", "--kind", "null", "--target", "business",
            "--window-start", "2019-01-01", "--window-end", "2023-12-31",
            "--n-events", "9", "--n-independent", "9", "--looks-in-question", "2",
            "--looks-total", "2", "--era-sign", "1", "--era-sign", "-1",
            "--data-use", "research_only:sharadar"]  # fmt: skip
    r = CliRunner().invoke(app, args)
    assert r.exit_code == 0, r.output
    out = CliRunner().invoke(app, ["discovery", "findings"]).output
    assert "f-1" in out and "campaign" in out and "target=business" in out
    line = json.loads((tmp_path / "data" / "discovery" / "findings.jsonl").read_text())
    assert line["era_signs"] == [1, -1]
    assert line["data_use"] == "research_only:sharadar"


def test_a_campaign_finding_cannot_be_promoted(tmp_path: Path) -> None:
    folder = tmp_path / "c"
    folder.mkdir()
    (folder / "LOOKLOG.txt").write_text("x")
    p = tmp_path / "findings.jsonl"
    record_campaign(
        p, known_at=T, folder=folder, question_id="c", statement="s", kind="effect",
        target="return", window=("2019-01-01", "2023-12-31"), effect=0.1, t=9.0, n_events=1,
        n_independent=1, era_signs=[], looks_in_question=1, looks_total=1,
    )  # fmt: skip
    with pytest.raises(RecordError, match="campaign"):
        append_status(p, "f-1", "promote", "x", T, PROMO)


def _camp(tmp_path: Path, **kw: object) -> dict[str, object]:
    folder = tmp_path / "camp"
    folder.mkdir(exist_ok=True)
    (folder / "LOOKLOG.txt").write_text("x")
    args: dict[str, object] = {
        "known_at": T, "folder": folder, "question_id": "c", "statement": "s", "kind": "null",
        "target": "return", "window": ("2019-01-01", "2023-12-31"), "effect": None, "t": None,
        "n_events": 10, "n_independent": 5, "era_signs": [1, -1, 0], "looks_in_question": 1,
        "looks_total": 2,
    }  # fmt: skip
    return record_campaign(tmp_path / "f.jsonl", **{**args, **kw})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad",
    [
        {"n_events": -1},
        {"n_independent": -1},
        {"n_independent": 11},
        {"looks_in_question": 3},
        {"looks_in_question": -1},
        {"looks_total": -1},
        {"window": ("2023-12-31", "2019-01-01")},
        {"window": ("soon", "2023-12-31")},
        {"era_signs": [2]},
        {"era_signs": [1, -3]},
    ],
)
def test_record_campaign_refuses_invalid_counts_windows_and_era_signs(
    tmp_path: Path, bad: dict[str, object]
) -> None:
    with pytest.raises(RecordError):
        _camp(tmp_path, **bad)
    assert not (tmp_path / "f.jsonl").exists()


def test_record_campaign_stores_an_absolute_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "camp").mkdir()
    (tmp_path / "camp" / "LOOKLOG.txt").write_text("x")
    monkeypatch.chdir(tmp_path)
    row = _camp(tmp_path, folder=Path("camp"))
    stored = row["campaign"]["folder"]  # type: ignore[index]
    assert Path(stored).is_absolute() and Path(stored) == (tmp_path / "camp").resolve()


def test_append_status_checks_the_move_inside_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The transition is derived while the findings lock is held, so a rival's retire that
    lands first is seen by the check instead of being appended over."""
    import fcntl

    from tradepartner.discovery import records

    p = tmp_path / "findings.jsonl"
    append_finding(p, _row("effect"))
    locked = {"on": False}
    real_flock = fcntl.flock

    def spy(fd: int, op: int) -> None:
        locked["on"] = op == fcntl.LOCK_EX
        real_flock(fd, op)

    real_derive = records.derive_status
    seen: list[bool] = []

    def derive(rows: list[dict[str, object]], fid: str) -> str:
        seen.append(locked["on"])
        return real_derive(rows, fid)

    monkeypatch.setattr(records.fcntl, "flock", spy)
    monkeypatch.setattr(records, "derive_status", derive)
    append_status(p, "f-1", "retire", "mine", T)
    assert seen == [True]


def test_an_append_after_a_final_row_without_a_newline_keeps_both_rows(tmp_path: Path) -> None:
    p = tmp_path / "findings.jsonl"
    append_finding(p, _row("null", "look-1"))
    p.write_text(p.read_text().rstrip("\n"))  # the last row lost its newline
    append_finding(p, _row("null", "look-2"))
    assert [r["look_ids"] for r in verified_rows(p)] == [["look-1"], ["look-2"]]
    assert len(p.read_text().splitlines()) == 2


def test_every_explore_outcome_has_a_target_kind() -> None:
    from tradepartner.explore.spec import OUTCOMES

    for outcome in OUTCOMES:
        assert target_kind(outcome) in ("return", "risk", "business")
