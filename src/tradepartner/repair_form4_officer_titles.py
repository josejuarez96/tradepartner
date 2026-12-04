"""Manifest-gated, offline backfill of filed Form 4 officer titles (#3973)."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from tradepartner.adapters.edgar import parse_form4
from tradepartner.adapters.edgar_insider_bulk import read_insider_bulk
from tradepartner.adapters.form4_archive import row_digest
from tradepartner.config import Settings
from tradepartner.ingest import SourceRun, write_run
from tradepartner.repair import (
    REPAIR,
    REPAIRED,
    RepairRefused,
    known_dates,
    refuse_inside_open_window,
    release_refusal,
)
from tradepartner.repair_form4_roles import sha_file
from tradepartner.store.db import open_for_write, open_read_only, utc_now


class OfficerTitleRepairRefused(ValueError):
    """A source, manifest, stored row, or release could not be verified."""


def _source_rows(path: Path, accession: str | None) -> dict[tuple[str, str, int], str | None]:
    if accession is not None:
        return {
            (accession, row.filer_cik, row.line_no): row.officer_title
            for row in parse_form4(path.read_text()).transactions
        }
    return {
        (number, row.filer_cik, row.line_no): row.officer_title
        for number, filing in read_insider_bulk(path).accessions.items()
        if len({row.filer_cik for row in filing.transactions}) == 1
        for row in filing.transactions
    }


def build_manifest(
    settings: Settings,
    zips: Iterable[Path],
    xml_files: Mapping[str, Path],
    output: Path,
) -> dict[str, int]:
    """Compare cached bulk zips and accession-keyed XML files with stored NULL titles.

    Each XML accession must be supplied explicitly; an arbitrary filename is never
    taken as an accession. Unmatched stored rows are counted for review.
    """
    candidates: dict[tuple[str, str, str, int], tuple[str, str, str | None]] = {}
    for accession, path in [*((None, path) for path in zips), *xml_files.items()]:
        resolved = path.resolve()
        digest = sha_file(resolved)
        for key, title in _source_rows(resolved, accession).items():
            source = "sec_form4_xml" if accession is not None else "sec_insider_bulk"
            source_key = (source, *key)
            if source_key in candidates:
                raise OfficerTitleRepairRefused(f"duplicate cached transaction {key}")
            candidates[source_key] = (str(resolved), digest, title)
    entries: list[dict[str, Any]] = []
    scanned = unmatched = already_titled = 0
    with open_read_only(settings) as conn:
        cursor = conn.execute("SELECT * FROM sec_form4_transactions")
        columns = [column[0] for column in cursor.description]
        while batch := cursor.fetchmany(10_000):
            for values in batch:
                stored = dict(zip(columns, values, strict=True))
                accession, filer, line = (
                    stored["accession"],
                    stored["filer_cik"],
                    stored["line_no"],
                )
                source, old = stored["source"], stored["officer_title"]
                scanned += 1
                candidate = candidates.get((source, accession, filer, line))
                if candidate is None:
                    unmatched += 1
                    continue
                source_path, digest, title = candidate
                if old is not None:
                    already_titled += 1
                    if old != title:
                        raise OfficerTitleRepairRefused(
                            f"stored title differs for {(accession, filer, line)}"
                        )
                elif title is not None:
                    entries.append(
                        {
                            "key": [accession, filer, line],
                            "path": source_path,
                            "sha256": digest,
                            "title": title,
                            "source": source,
                            "stored_digest": row_digest(stored),
                        }
                    )
    entries.sort(key=lambda entry: entry["key"])
    summary = {
        "scanned": scanned,
        "matched": scanned - unmatched,
        "unmatched": unmatched,
        "already_titled": already_titled,
        "would_fill": len(entries),
    }
    output.write_text(
        json.dumps({"version": 1, "summary": summary, "rows": entries}, indent=2) + "\n"
    )
    return summary


def repair_form4_officer_titles(
    settings: Settings,
    manifest: Path,
    release: str,
    expect_rows: int,
    *,
    apply: bool = False,
) -> int:
    """Validate the reviewed manifest; change only officer_title when applying."""
    try:
        body = manifest.read_bytes()
        document = json.loads(body)
        if document["version"] != 1 or not isinstance(document["rows"], list):
            raise ValueError("unsupported manifest")
        entries = document["rows"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise OfficerTitleRepairRefused(f"invalid manifest: {exc}") from exc
    if len(entries) != expect_rows:
        raise OfficerTitleRepairRefused("manifest count differs from --expect-rows")
    verified: dict[tuple[str, str | None], dict[tuple[str, str, int], str | None]] = {}
    seen: set[tuple[str, str, int]] = set()
    planned: list[tuple[str, tuple[str, str, int], dict[str, Any]]] = []
    # Hash and parse every distinct source before the store opens: no write lock is held
    # while a large zip is read.
    for entry in entries:
        key = tuple(entry["key"])
        if len(key) != 3 or key in seen or not isinstance(key[2], int):
            raise OfficerTitleRepairRefused(f"invalid or repeated key {key}")
        seen.add(key)
        path = Path(entry["path"])
        name = str(path.resolve())
        xml_accession = key[0] if entry["source"] == "sec_form4_xml" else None
        source_key = (name, xml_accession)
        if source_key not in verified:
            if name != entry["path"] or sha_file(path) != entry["sha256"]:
                raise OfficerTitleRepairRefused(f"cached source changed: {name}")
            verified[source_key] = _source_rows(path, xml_accession)
        title = verified[source_key].get(key)
        if title is None or title != entry["title"]:
            raise OfficerTitleRepairRefused(f"cached title differs for {key}")
        planned.append((title, key, entry))
    context = open_for_write(settings) if apply else open_read_only(settings)
    with context as conn:
        refusal = release_refusal(conn, release)
        if refusal is not None:
            raise OfficerTitleRepairRefused(refusal)
        changes: list[tuple[str, tuple[str, str, int], datetime]] = []
        for title, key, entry in planned:
            cursor = conn.execute(
                "SELECT * FROM sec_form4_transactions "
                "WHERE accession = ? AND filer_cik = ? AND line_no = ?",
                list(key),
            )
            values = cursor.fetchone()
            if values is None:
                raise OfficerTitleRepairRefused(f"stored row changed for {key}")
            stored = dict(zip((column[0] for column in cursor.description), values, strict=True))
            if (
                stored["officer_title"] is not None
                or stored["source"] != entry["source"]
                or row_digest(stored) != entry["stored_digest"]
            ):
                raise OfficerTitleRepairRefused(f"stored row changed for {key}")
            changes.append((title, key, stored["known_at"]))
        if apply and changes:
            try:
                refuse_inside_open_window(conn, known_dates(row[2] for row in changes))
            except RepairRefused as exc:
                raise OfficerTitleRepairRefused(str(exc)) from exc
            now = utc_now()
            for title, key, _ in changes:
                conn.execute(
                    "UPDATE sec_form4_transactions SET officer_title = ?, ingested_at = ? "
                    "WHERE accession = ? AND filer_cik = ? AND line_no = ? "
                    "AND officer_title IS NULL",
                    [title, now, *key],
                )
            write_run(
                conn,
                uuid.uuid4().hex,
                now,
                now,
                SourceRun(
                    "edgar",
                    REPAIRED,
                    0,
                    "",
                    f"form4 officer titles: {len(changes)} rows; release {release}; "
                    f"manifest sha256 {hashlib.sha256(body).hexdigest()}",
                ),
                REPAIR,
            )
    return len(changes)
