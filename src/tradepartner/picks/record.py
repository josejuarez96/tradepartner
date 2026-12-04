"""The pick book's own records, separate from the strategy journal: append-only JSONL
files under `PicksConfig.data_dir`. A list is hash-chained (each record hashes the one
before), so an edit shows on the next read; the code never rewrites a line."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from tradepartner.picks.rules import Pick, PickList

LISTS = "lists.jsonl"
OPENED = "opened.jsonl"
EQUITY = "equity.jsonl"


class RecordError(Exception):
    """A list is refused or the chain does not verify."""


def _append(path: Path, row: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _rows(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln]


def _digest(prev: str, body: dict[str, object]) -> str:
    return hashlib.sha256((prev + json.dumps(body, sort_keys=True)).encode()).hexdigest()


def append_chained(path: Path, body: dict[str, object]) -> None:
    """Append `body` to a hash-chained JSONL file: the row also carries the hash of the row
    before and its own, so an edit shows on the next `read_chained`."""
    rows = _rows(path)
    prev = str(rows[-1]["hash"]) if rows else ""
    _append(path, {**body, "prev": prev, "hash": _digest(prev, body)})


def read_chained(path: Path) -> list[dict[str, object]]:
    """The bodies of a hash-chained file in order, after checking every link. Raises
    `RecordError` for an edited, dropped or reordered row; a missing file is empty."""
    prev, out = "", []
    for row in _rows(path):
        body = {k: v for k, v in row.items() if k not in ("prev", "hash")}
        if row.get("prev") != prev or row.get("hash") != _digest(prev, body):
            raise RecordError(f"{path.name} does not verify (edited or reordered)")
        prev = str(row["hash"])
        out.append(body)
    return out


def stored_lists(directory: Path) -> list[PickList]:
    """Every stored list in order, after checking the hash chain."""
    prev, out = "", []
    for row in _rows(directory / LISTS):
        keys = ("list_date", "known_at", "picks", "model", "prompt_version")
        if "model" not in row:
            raise RecordError("an old-format list row (no model); start a fresh data directory")
        body = {k: row[k] for k in keys}
        if row["prev"] != prev or row["hash"] != _digest(prev, body):
            raise RecordError("the list record does not verify (edited or reordered)")
        prev = str(row["hash"])
        picks = tuple(Pick(str(p[0]), float(p[1]), str(p[2])) for p in row["picks"])  # type: ignore[attr-defined]
        out.append(
            PickList(
                datetime.fromisoformat(str(row["list_date"])).date(),
                picks,
                str(row["model"]),
                str(row["prompt_version"]),
                datetime.fromisoformat(str(row["known_at"])),
            )
        )
    return out


def _core(x: PickList) -> tuple[object, ...]:
    """What a stored list holds: the ledger-only fields of a pick file are not compared."""
    plain = [(p.ticker, p.weight, p.reason) for p in x.picks]
    return (x.list_date, plain, x.model, x.prompt_version)


def store_list(
    directory: Path, picks: PickList, known_at: datetime, max_lists: int, *, weekly: bool = True
) -> bool:
    """Append `picks` with a UTC `known_at`. True when newly stored, False when the same
    list is already there. A different list for a stored date, an older date than the last
    one, or a list past `max_lists` is refused; a `weekly` book also takes one list a week.
    `directory` is the one book's own folder: books never share records."""
    if known_at.tzinfo is None or known_at.utcoffset() is None:
        raise RecordError("known_at must be tz-aware")
    have = stored_lists(directory)
    for old in have:
        if old.list_date == picks.list_date:
            if _core(old) == _core(picks):
                return False
            raise RecordError(f"a list for {picks.list_date} is stored; lists are not edited")
    week = picks.list_date.isocalendar()[:2]
    if weekly and any(old.list_date.isocalendar()[:2] == week for old in have):
        raise RecordError("a list for this week is already stored; one list per week")
    if have and picks.list_date < have[-1].list_date:
        raise RecordError("older than the last stored list")
    if len(have) >= max_lists:
        raise RecordError(f"{max_lists} lists are done; the book stops")
    rows = _rows(directory / LISTS)
    prev = str(rows[-1]["hash"]) if rows else ""
    body: dict[str, object] = {
        "list_date": picks.list_date.isoformat(),
        "known_at": known_at.astimezone(UTC).isoformat(),
        "picks": [[p.ticker, p.weight, p.reason] for p in picks.picks],
        "model": picks.model,
        "prompt_version": picks.prompt_version,
    }
    _append(directory / LISTS, {**body, "prev": prev, "hash": _digest(prev, body)})
    return True


def note_opened(directory: Path, book_id: str, ticker: str, at: datetime) -> None:
    """Remember the pick book sent an order for `ticker` on `book_id`'s account."""
    row: dict[str, object] = {
        "book": book_id,
        "ticker": ticker,
        "at": at.astimezone(UTC).isoformat(),
    }
    _append(directory / OPENED, row)


def opened_tickers(directory: Path, book_id: str) -> set[str]:
    """Every ticker the pick book has sent an order for on `book_id`'s account."""
    return {str(r["ticker"]) for r in _rows(directory / OPENED) if r.get("book") == book_id}


def note_equity(directory: Path, at: datetime, equity: float) -> None:
    """Append one account equity snapshot."""
    _append(directory / EQUITY, {"at": at.astimezone(UTC).isoformat(), "equity": equity})


def equity_snapshots(directory: Path) -> list[tuple[datetime, float]]:
    """The snapshots in order."""
    return [
        (datetime.fromisoformat(str(r["at"])), float(str(r["equity"])))
        for r in _rows(directory / EQUITY)
    ]
