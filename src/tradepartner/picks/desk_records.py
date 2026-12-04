"""Convert the analyst's dated review into record-only pick-file rows."""

from __future__ import annotations

import csv
import io
import re
from datetime import UTC, datetime
from pathlib import Path

from tradepartner.picks import journal
from tradepartner.picks.rules import parse_pick_file


def stop_reason(notes: str) -> str | None:
    """The analyst's own stated reason for stopping under the name minimum."""
    match = re.search(r"^Stop reason:\s*(.+)$", notes, re.MULTILINE)
    return match.group(1).strip() if match else None


def journal_under_minimum(
    directory: Path, book: str, run_id: str, notes: str, count: int, minimum: int
) -> bool:
    """Journal an under-minimum desk stop with the analyst's stated reason."""
    reason = stop_reason(notes)
    return journal.note(
        directory,
        book,
        journal.REFUSED_LIST,
        datetime.now(UTC),
        key=run_id,
        run_id=run_id,
        reason=journal.clip([reason])[0] if reason else None,
        lines=[f"analyst draft has {count} names, under the {minimum} minimum"],
    )


def _flat(text: str | None) -> str:
    """Model-written reason text as one bounded line (it is data, never a command)."""
    return " ".join(str(text or "").split())[: journal.MAX_LINE_CHARS]


def _reviewed(notes: str) -> dict[str, dict[str, str]] | None:
    """The analyst's REVIEWED block by ticker, or None when the notes carry none."""
    _, sep, rest = notes.partition("=== REVIEWED ===\n")
    if not sep or "=== END REVIEWED ===" not in rest:
        return None
    block = rest.split("=== END REVIEWED ===", 1)[0]
    reviewed = list(csv.DictReader(io.StringIO(block)))
    required = {"ticker", "status", "probability", "horizon", "comparison", "reason"}
    if not reviewed or not required <= set(reviewed[0]):
        raise ValueError("reviewed block needs ticker,status,probability,horizon,comparison,reason")
    named = {str(r["ticker"]).strip().upper(): r for r in reviewed}
    if len(named) != len(reviewed):
        raise ValueError("duplicate reviewed ticker")
    return named


def _same_forecast(
    probability: float | None, horizon: int | None, comparison: str | None, r: dict[str, str]
) -> bool:
    """The review row states the draft's forecast (numbers compared as numbers)."""
    try:
        p, h = float(r["probability"]), int(r["horizon"].strip())
    except ValueError:
        return False
    return (
        probability is not None
        and horizon == h
        and abs(probability - p) < 1e-9
        and comparison == r["comparison"].strip()
    )


def untraded_file(draft_text: str, final_text: str, notes: str, book: str, run_id: str = "") -> str:
    """Build a prediction-only file from reviewed passes and draft names the skeptic cut.

    A cut keeps the analyst's draft forecast and side. Rejections with no probability are
    candidate records, not forecasts. With no review block only the cuts are recorded; a
    review block that disagrees with the draft is refused whole.
    """
    if book not in ("slow", "fast"):
        raise ValueError("book must be slow or fast")
    draft = parse_pick_file(draft_text)
    final = parse_pick_file(final_text)
    if draft.list_date != final.list_date:
        raise ValueError("draft and final list dates differ")
    drafted = {p.ticker: p for p in draft.picks}
    kept = {p.ticker for p in final.picks}
    if not kept <= drafted.keys():
        raise ValueError("final contains a name outside the draft")
    named = _reviewed(notes)
    if named is not None and not drafted.keys() <= named.keys():
        raise ValueError("reviewed block omits a draft name")
    rows: list[list[str]] = []
    # A name the skeptic cut keeps the analyst's own draft forecast, whatever the notes say.
    for ticker, pick in drafted.items():
        if ticker in kept:
            continue
        if pick.probability is None or pick.horizon is None or not pick.comparison:
            # no stated forecast: the cut is kept as a candidate row, not a prediction
            rows.append([ticker, "0", pick.reason, "", "candidate", "", "", ""])
            continue
        direction = "short" if pick.weight < 0 else "long"
        rows.append(
            [ticker, "0", pick.reason, str(pick.probability), "skeptic_cut", str(pick.horizon),
             pick.comparison, direction]
        )  # fmt: skip
    for ticker, r in (named or {}).items():
        status = r["status"].strip().lower()
        if ticker in drafted:
            pick = drafted[ticker]
            if status != "pick":
                raise ValueError(f"{ticker}: a draft name must be a reviewed pick")
            if not _same_forecast(pick.probability, pick.horizon, pick.comparison, r):
                raise ValueError(f"{ticker}: draft forecast disagrees with review")
            continue
        probability = r["probability"].strip()
        if status == "pass" or (status == "reject" and probability):
            source = "analyst_pass"  # a stated probability is a forecast, whatever the label
        elif status == "reject":
            source = "candidate"
        else:
            raise ValueError(f"{ticker}: status must be pass or reject for a name not drafted")
        if source == "analyst_pass" and not probability:
            raise ValueError(f"{ticker}: untraded forecast needs probability")
        rows.append(
            [ticker, "0", _flat(r["reason"]), probability, source, r["horizon"].strip(),
             r["comparison"].strip(), "long"]
        )  # fmt: skip
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(
        [
            "ticker",
            "weight",
            "reason",
            "probability",
            "source",
            "horizon",
            "comparison",
            "direction",
        ]
    )
    writer.writerows(rows)
    run = f"run_id: {run_id}\n" if run_id else ""
    return (
        f"list_date: {draft.list_date}\nmodel: {draft.model}\n"
        f"prompt_version: {final.prompt_version}\n{run}data_use: own\n" + output.getvalue()
    )
