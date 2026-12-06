"""A deterministic synthetic EDGAR store for the data-processing v2 benchmark (DP3, #4035).

`generate(spec, root)` writes, for `spec.ciks` issuers, the files a cache-only EDGAR
run reads: every quarter's `form.idx` (`sec/full-index/`), a `submissions.zip` (the
filings each CIK's payload stamps) and a `companyfacts.zip` (each CIK's facts). It
streams one CIK at a time, so the generating process stays small whatever the size.
The bytes are a pure function of the spec: `digest(root)` hashes them.

`SyntheticSource` is the real `EdgarFilingSource` (its index path, `_Recorded`-facing
adapter state, stamps and caches) with only the payload answers that would need HTML
or SEC itself read from those zips: cover pages, headers, companyfacts, the snapshot.
`run_seed(...)` drives today's `--rebuild-index` session over it, which is the pass
this benchmark records (the quarter chunks, then the one final pass over every CIK).
It runs in its own process (`python synthetic_store.py run ...`), so `ru_maxrss` is
that pass's alone. The probes (`tradepartner.progress.ResourceProbe`) time its
connection holds and mark its phases.

Defaults follow the spec's synthetic benchmark: 1x = 1,000 CIKs, 4x = 4,000, each with
40 filings and about 400 facts, and one coupled pair (a co-registrant accession) per
`pair_every` CIKs. Never opens a store outside `root`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

EASTERN = ZoneInfo("America/New_York")
USER_AGENT = "TradePartner bench-agent bench@example.com"
#: The night the benchmark's seed runs: after the last synthetic filing, in a quarter
#: that holds none (its `form.idx` is header-only), so no daily file is ever listed.
SEED_NIGHT = datetime(2026, 1, 15, 23, 30, tzinfo=EASTERN)
#: When the synthetic SEC "generated" every quarter file (a fixed instant: the bytes never change).
LAST_MODIFIED = datetime(2026, 1, 3, 12, 0, tzinfo=UTC)
HEADER = (
    "Description:           Master Index of EDGAR Dissemination Feed by Form Type\n"
    "Last Data Received:    December 31, 2025\n"
    "Comments:              synthetic\n"
    "Anonymous FTP:         ftp://ftp.sec.gov/edgar/\n\n\n\n"
    "Form Type   Company Name                                                  CIK         "
    "Date Filed  File Name\n" + "-" * 140 + "\n"
)
_FIXED_ZIP_TIME = (2025, 1, 1, 0, 0, 0)
_EXCHANGES = ("NYSE", "Nasdaq")


@dataclass(frozen=True)
class Spec:
    """The size and shape of one synthetic store. Every field decides the bytes."""

    ciks: int
    seed: int = 7
    first_year: int = 2025
    #: Filings per CIK; the first `cover_filings` of them are cover forms with facts.
    filings_per_cik: int = 40
    cover_filings: int = 4
    facts_per_cik: int = 400
    #: Every `pair_every`-th CIK shares one accession with the next (a co-registrant pair).
    pair_every: int = 20


@dataclass(frozen=True)
class Filing:
    """One accession as the synthetic SEC lists it under one CIK."""

    cik: str
    name: str
    form: str
    accession: str
    accepted: datetime
    filed_on: date
    cover: bool


def cik_of(index: int) -> str:
    """The 10-digit CIK of the `index`-th issuer."""
    return f"{1_000_000 + index:010d}"


def issuer(index: int) -> tuple[str, str, str]:
    """(name, ticker, exchange) of the `index`-th issuer."""
    return f"Synthetic {index} Corp", f"S{index:05d}", _EXCHANGES[index % 2]


def filings_of(spec: Spec, index: int) -> list[Filing]:
    """The `index`-th issuer's filings, a pure function of (seed, index): `cover_filings`
    10-K/10-Q spread over the first year's quarters, the rest Form 4s and 8-Ks, plus
    the shared accession when this CIK is half of a coupled pair."""
    rng = random.Random(f"{spec.seed}:{index}")
    cik = cik_of(index)
    name = issuer(index)[0]
    out: list[Filing] = []
    year = spec.first_year
    for n in range(spec.filings_per_cik):
        cover = n < spec.cover_filings
        quarter = n % 4 if cover else rng.randrange(4)
        day = date(year, 3 * quarter + 1, 1) + timedelta(days=rng.randrange(0, 85))
        day = min(day, date(year, 12, 31))
        accepted = datetime.combine(day, time(17, rng.randrange(0, 59)), tzinfo=EASTERN)
        form = ("10-K" if quarter == 3 else "10-Q") if cover else rng.choice(("4", "4", "4", "8-K"))
        out.append(
            Filing(
                cik,
                name,
                form,
                f"{cik}-{year % 100:02d}-{n + 1:06d}",
                accepted.astimezone(UTC),
                day,
                cover,
            )
        )
    return out


def pair_filing(spec: Spec, index: int) -> Filing | None:
    """The accession CIKs `index` and `index + 1` both list, when `index` leads a pair."""
    if spec.pair_every <= 0 or index % spec.pair_every != 0:
        return None
    cik = cik_of(index)
    day = date(spec.first_year, 6, 15)
    accepted = datetime.combine(day, time(16, 30), tzinfo=EASTERN).astimezone(UTC)
    return Filing(
        cik,
        issuer(index)[0],
        "8-K",
        f"{cik}-{spec.first_year % 100:02d}-900001",
        accepted,
        day,
        False,
    )


def _quarter(day: date) -> tuple[int, int]:
    return day.year, (day.month - 1) // 3 + 1


def _line(filing: Filing, cik: str) -> str:
    path = f"edgar/data/{int(cik)}/{filing.accession}.txt"
    return (
        f"{filing.form:<17}{filing.name:<62}{int(cik):<12}{filing.filed_on.isoformat():<12}{path}\n"
    )


def facts_of(spec: Spec, index: int, filings: Sequence[Filing]) -> list[list[Any]]:
    """The `index`-th issuer's facts as [accession, as_of_date, value], about
    `facts_per_cik` of them spread across its cover filings."""
    covers = [f for f in filings if f.cover]
    if not covers:
        return []
    rng = random.Random(f"{spec.seed}:facts:{index}")
    per = max(spec.facts_per_cik // len(covers), 1)
    rows: list[list[Any]] = []
    base = 1_000_000.0 + 1_000.0 * index
    for filing in covers:
        for k in range(per):
            as_of = filing.filed_on - timedelta(days=k + 1)
            rows.append([filing.accession, as_of.isoformat(), base + rng.randrange(1_000) + k])
    return rows


def _zip_write(archive: zipfile.ZipFile, member: str, payload: object) -> None:
    info = zipfile.ZipInfo(member, date_time=_FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    archive.writestr(info, json.dumps(payload, separators=(",", ":"), sort_keys=True))


def paths(root: Path) -> dict[str, Path]:
    """Where `generate` writes under `root`."""
    return {
        "submissions": root / "sec" / "submissions.zip",
        "facts": root / "sec" / "companyfacts.zip",
        "index": root / "sec" / "full-index",
    }


def generate(spec: Spec, root: Path) -> dict[str, int]:
    """Write the synthetic caches under `root`, one CIK at a time; return row counts
    (`filings`, `facts`, `index_lines`). Deterministic for a given spec."""
    where = paths(root)
    where["submissions"].parent.mkdir(parents=True, exist_ok=True)
    lines: dict[tuple[int, int], list[tuple[str, str, str]]] = {}
    pending_pair: Filing | None = None
    counts = {"filings": 0, "facts": 0, "index_lines": 0}
    with (
        zipfile.ZipFile(where["submissions"], "w") as subs,
        zipfile.ZipFile(where["facts"], "w") as facts,
    ):
        for index in range(spec.ciks):
            cik = cik_of(index)
            filings = filings_of(spec, index)
            shared = pending_pair
            pending_pair = pair_filing(spec, index) if index + 1 < spec.ciks else None
            extra = [pending_pair] if pending_pair is not None else []
            if shared is not None:
                extra.append(shared)
            stamped = [*filings, *extra]
            _zip_write(
                subs,
                f"CIK{cik}.json",
                [
                    [f.accession, f.form, f.accepted.isoformat(), f.filed_on.isoformat()]
                    for f in stamped
                ],
            )
            rows = facts_of(spec, index, filings)
            _zip_write(facts, f"CIK{cik}.json", rows)
            for f in stamped:
                lines.setdefault(_quarter(f.filed_on), []).append((f.form, cik, _line(f, cik)))
            counts["filings"] += len(stamped)
            counts["facts"] += len(rows)
    for year, number in _quarters(spec):
        body = HEADER + "".join(line for _, _, line in sorted(lines.get((year, number), [])))
        target = where["index"] / str(year) / f"QTR{number}" / "form.idx"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
        counts["index_lines"] += len(lines.get((year, number), []))
    return counts


def _quarters(spec: Spec) -> list[tuple[int, int]]:
    """Every quarter from the first year through the seed night's (the last is empty)."""
    end = _quarter(SEED_NIGHT.date())
    return [
        (y, q) for y in range(spec.first_year, end[0] + 1) for q in range(1, 5) if (y, q) <= end
    ]


def digest(root: Path) -> str:
    """sha256 over every generated byte, in a fixed order; equal for equal specs."""
    where = paths(root)
    h = hashlib.sha256()
    for name in ("submissions", "facts"):
        with zipfile.ZipFile(where[name]) as archive:
            for member in sorted(archive.namelist()):
                h.update(member.encode())
                h.update(archive.read(member))
    for file in sorted(where["index"].rglob("form.idx")):
        h.update(str(file.relative_to(where["index"])).encode())
        h.update(file.read_bytes())
    return h.hexdigest()


def handler(root: Path) -> httpx.MockTransport:
    """A transport serving the quarter files from disk. Any other request is a bug."""
    index = paths(root)["index"]

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        prefix = "https://www.sec.gov/Archives/edgar/"
        if url.startswith(prefix + "full-index/"):
            year, quarter, _ = url.removeprefix(prefix + "full-index/").split("/")
            body = index / year / quarter / "form.idx"
            if not body.is_file():
                return httpx.Response(404)
            headers = {
                "ETag": f'"{year}{quarter}"',
                "Last-Modified": format_datetime(LAST_MODIFIED, usegmt=True),
            }
            return httpx.Response(200, content=body.read_bytes(), headers=headers)
        if url.startswith(prefix + "daily-index/") and url.endswith("index.json"):
            return httpx.Response(200, json={"directory": {"item": []}})
        if url.endswith("financial-statement-notes-data-sets"):
            link = "/files/dera/data/financial-statement-notes-data-sets/2025_12_notes.zip"
            return httpx.Response(200, text=f'<html><a href="{link}">2025_12</a></html>')
        raise AssertionError(f"unrouted request in the synthetic SEC: {url}")

    return httpx.MockTransport(handle)


def settings_for(root: Path, spec: Spec) -> Any:
    """Settings whose store and EDGAR cache live under `root`; the store is initialised."""
    from tradepartner.config import Settings
    from tradepartner.store.db import open_for_write
    from tradepartner.store.schema import init_schema

    settings = Settings(
        _env_file=None,
        sec_edgar_user_agent=USER_AGENT,
        store={"path": str(root / "store" / "store.duckdb"), "lock_retry_seconds": 1},
        edgar={
            "index_first_year": spec.first_year,
            "cache_dir": str(root / "edgar-cache"),
            "stamp_sgml_check": False,
        },
    )
    fast = settings.edgar.model_copy(
        update={"requests_per_second": 1e6, "shared_rate_limit": False}
    )
    settings = settings.model_copy(update={"edgar": fast})
    Path(settings.store.path).parent.mkdir(parents=True, exist_ok=True)
    with open_for_write(settings) as conn:
        init_schema(conn)
    return settings


def make_source(settings: Any, root: Path, clock: Any) -> Any:
    """The real `EdgarFilingSource`, with only the payload answers read from the zips."""
    from tradepartner.adapters import edgar_source as module
    from tradepartner.adapters.edgar_source import EdgarFilingSource, SubmissionRecord
    from tradepartner.adapters.filings import (
        CompanySnapshotEntry,
        CoverListing,
        CoverPage,
        DelistingFiling,
        FactRecord,
        FilenameListing,
        FilingEvent,
        FilingHeader,
        SecFormFiling,
        StatementFactRecord,
    )

    where = paths(root)

    class SyntheticSource(EdgarFilingSource):
        def __init__(self) -> None:
            super().__init__(settings, client=httpx.Client(transport=handler(root)), clock=clock)
            self._subs = zipfile.ZipFile(where["submissions"])
            self._cf = zipfile.ZipFile(where["facts"])

        def _member(self, archive: zipfile.ZipFile, cik: str) -> list[list[Any]]:
            try:
                return list(json.loads(archive.read(f"CIK{cik}.json")))
            except KeyError:
                return []

        def _fetch_submissions(self, cik: str, wanted: set[str]) -> Any:
            records = {
                a: SubmissionRecord(a, form, "doc.htm", True, datetime.fromisoformat(at))
                for a, form, at, _ in self._member(self._subs, cik)
            }
            return module._Submissions(records, [], self._clock())

        def companies_snapshot(self) -> list[CompanySnapshotEntry]:
            now = self._clock()
            entries = [
                CompanySnapshotEntry(cik_of(i), issuer(i)[0], issuer(i)[1], issuer(i)[2], now)
                for i in range(_ciks_in(self._subs))
            ]
            entries.append(
                CompanySnapshotEntry("0000884394", "SPDR S&P 500", "SPY", "NYSE_ARCA", now)
            )
            return entries

        def _ensure_fsn(self) -> None:
            return None

        def _cached_fsn_periods(self) -> list[str]:
            return []

        def _load_fsn_manifest(self, period: str) -> dict[str, Any] | None:
            return None

        def _unread_runs(self) -> dict[str, int]:
            return {}

        def _stamped(self, cik: str) -> list[tuple[str, str, datetime]]:
            return [
                (a, form, datetime.fromisoformat(at))
                for a, form, at, _ in self._member(self._subs, cik)
            ]

        def cover_pages(self, cik: str) -> list[CoverPage]:
            index = int(cik) - 1_000_000
            ticker, exchange = issuer(index)[1:]
            return [
                CoverPage(cik, a, at, (CoverListing("Common Stock", ticker, exchange),))
                for a, form, at in self._stamped(cik)
                if form in ("10-K", "10-Q")
            ]

        def filing_headers(self, cik: str, forms: Sequence[str]) -> list[FilingHeader]:
            return [
                FilingHeader(cik, a, form, 3571, at)
                for a, form, at in self._stamped(cik)
                if form in forms
            ]

        def delistings(self, since: datetime | None = None) -> list[DelistingFiling]:
            return []

        def facts(self, cik: str, names: Sequence[str]) -> list[FactRecord]:
            accepted = {a: at for a, _, at in self._stamped(cik)}
            return [
                FactRecord(
                    cik,
                    "EntityCommonStockSharesOutstanding",
                    date.fromisoformat(as_of),
                    "",
                    float(value),
                    accession,
                    accepted[accession],
                )
                for accession, as_of, value in self._member(self._cf, cik)
                if accession in accepted
            ]

        def statement_facts(self, cik: str) -> list[StatementFactRecord]:
            return []

        def filing_events(self, cik: str) -> list[FilingEvent]:
            return []

        def filename_listings(self, cik: str) -> list[FilenameListing]:
            return []

        def sec_forms_13d(self, subjects: frozenset[str] | None = None) -> list[SecFormFiling]:
            return []

    return SyntheticSource()


def _ciks_in(archive: zipfile.ZipFile) -> int:
    return len(archive.namelist())


def run_seed(root: Path, spec: Spec) -> dict[str, Any]:
    """Today's `--rebuild-index` over the synthetic caches, in this process; returns
    the measured result (peak RSS by phase, holds, temp bytes, rows, seconds).

    The run row is `edgar_index`'s own; the probe's fields are written on a
    `bench_probe` run row beside it (the DP3 test reads them back)."""
    import time as clock_module

    from tradepartner import ingest as ingest_module
    from tradepartner.adapters.prices import Bar, CorporateAction, PriceSource
    from tradepartner.progress import Progress, ResourceProbe
    from tradepartner.store.db import open_for_write, open_read_only

    class NoPrices(PriceSource):
        def bars(self, security_ids: Sequence[str], start: date, end: date) -> list[Bar]:
            raise AssertionError("the seed asks for no prices")

        def corporate_actions(
            self, security_ids: Sequence[str], start: date, end: date
        ) -> list[CorporateAction]:
            raise AssertionError("the seed asks for no corporate actions")

    settings = settings_for(root, spec)
    store = Path(settings.store.path)
    probe = ResourceProbe([store.parent / f"{store.name}.tmp", store.parent / "tmp"])
    # ingest.py builds its own Progress and opens its own connections: hand it the probe.
    ingest_module.open_for_write = probe.wrap_connection(open_for_write, "write")  # type: ignore[assignment]
    ingest_module.open_read_only = probe.wrap_connection(open_read_only, "read")  # type: ignore[assignment]
    ingest_module.Progress = lambda job, cfg: Progress(job, cfg, probe)  # type: ignore[assignment,misc]
    source = make_source(settings, root, lambda: SEED_NIGHT)
    started = clock_module.monotonic()
    try:
        result = ingest_module.ingest_session(
            settings,
            prices=NoPrices(),
            filings=source,
            source="edgar",
            clock=lambda: SEED_NIGHT,
            rebuild_index=True,
        )
    finally:
        source.close()
    seconds = clock_module.monotonic() - started
    ok = result.ok
    if not ok:
        raise SystemExit(f"seed failed: {[(r.source, r.status, r.message) for r in result.runs]}")
    fields = probe.fields()
    message = _write_probe_row(settings, fields)
    phases = probe.phase_table()
    final = [p for p in phases if p["phase"] in _FINAL_PHASES]
    return {
        "ciks": spec.ciks,
        "seconds": round(seconds, 2),
        "fields": fields,
        "run_row_message": message,
        "phases": phases,
        "final_peak_rss_bytes": max((int(p["peak_rss_bytes"]) for p in final), default=0),
        "final_seconds": round(sum(float(p["seconds"]) for p in final), 2),
    }


#: The seed's phases after the last quarter chunk: today's final pass.
_FINAL_PHASES = (
    "prepare final",
    "final publish",
    "build master",
    "build delistings",
    "build classifications",
    "build chains",
    "fetch companies",
    "fetch statement facts",
    "fetch filing events",
    "build facts",
)


def _write_probe_row(settings: Any, fields: str) -> str:
    """The probe's clauses on an `ingestion_runs` row (`source = 'bench_probe'`)."""
    from tradepartner.store.db import open_for_write

    now = datetime.now(UTC)
    with open_for_write(settings) as conn:
        columns = [r[0] for r in conn.execute("DESCRIBE ingestion_runs").fetchall()]
        values: dict[str, Any] = {
            "run_id": "bench-probe",
            "source": "bench_probe",
            "mode": "bench",
            "status": "ok",
            "message": fields,
            "started_at": now,
            "finished_at": now,
        }
        use = [c for c in columns if c in values]
        conn.execute(
            f"INSERT INTO ingestion_runs ({', '.join(use)}) VALUES ({', '.join('?' for _ in use)})",
            [values[c] for c in use],
        )
        row = conn.execute(
            "SELECT message FROM ingestion_runs WHERE source = 'bench_probe' "
            "ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    return str(row[0])


#: CIKs per `maintain` batch in the benchmark: smaller than the 1x store, so 1x and 4x
#: both run many batches of one size and the P3 ratio measures the batch, not the store.
BENCH_BATCH_CIKS = 20
#: A Saturday noon: outside every quiet interval, so a run never pauses on the wall clock.
FREE_WALL = datetime(2026, 11, 28, 17, 0, tzinfo=UTC)


def maintain_settings(root: Path, spec: Spec) -> Any:
    """`settings_for` with the benchmark's batch size."""
    settings = settings_for(root, spec)
    import os

    update: dict[str, Any] = {"batch_ciks": BENCH_BATCH_CIKS}
    if os.environ.get("TP_BENCH_DUCKDB_MEMORY"):
        update["duckdb_memory_limit"] = os.environ["TP_BENCH_DUCKDB_MEMORY"]
    budget = settings.maintenance.model_copy(update=update)
    return settings.model_copy(update={"maintenance": budget})


def _edges() -> Any:
    from tradepartner import ingest_maintain as maintain

    return maintain.Edges(now=lambda: FREE_WALL, waiters=lambda settings: ())


def run_index(root: Path, spec: Spec) -> dict[str, Any]:
    """`maintain --stage index` over the synthetic SEC: the quarters only."""
    from tradepartner import ingest_maintain as maintain

    settings = maintain_settings(root, spec)
    source = make_source(settings, root, lambda: SEED_NIGHT)
    try:
        result = maintain.run_maintain(
            settings,
            source,
            clock=_Clock(),
            stages=("index",),
            edges=_edges(),
            echo=lambda line: None,
        )
    finally:
        source.close()
    if result.status != "ok":
        raise SystemExit(f"index failed: {result.status}: {result.message}")
    return {"quarters": result.quarters}


class _Clock:
    """The data clock: the seed night, then one millisecond later per read."""

    def __init__(self) -> None:
        self.now = SEED_NIGHT

    def __call__(self) -> datetime:
        self.now += timedelta(milliseconds=1)
        return self.now


def _kill_hooks() -> None:
    """P2 kill points from the environment: `TP_KILL_MID=n` SIGKILLs this process inside
    the n-th batch's write transaction, `TP_KILL_AFTER=n` right after the n-th batch
    commits. Each committed batch prints one JSON line first, so the parent sees it."""
    import os
    import signal

    from tradepartner import ingest_units as units
    from tradepartner.store import work_units

    mid, after = int(os.environ.get("TP_KILL_MID", 0)), int(os.environ.get("TP_KILL_AFTER", 0))
    record, calls = work_units.record_units, [0]

    def record_or_die(conn: Any, rows: Any) -> int:
        calls[0] += 1
        if calls[0] == mid:
            os.kill(os.getpid(), signal.SIGKILL)
        return record(conn, rows)

    run, done = units.run_batch, [0]

    def run_or_die(*args: Any, **kwargs: Any) -> Any:
        outcome = run(*args, **kwargs)
        print(json.dumps({"batch": outcome.status, "ciks": sorted(outcome.ciks)}), flush=True)
        done[0] += 1
        if done[0] == after:
            os.kill(os.getpid(), signal.SIGKILL)
        return outcome

    work_units.record_units = record_or_die  # type: ignore[assignment]
    units.run_batch = run_or_die  # type: ignore[assignment]


def run_maintain(root: Path, spec: Spec) -> dict[str, Any]:
    """`maintain` over every CIK's per-CIK stages, in this process (the index is
    committed already); returns peak RSS against the import baseline, the batches'
    holds, wall time and the closing row's fields."""
    import time as clock_module

    from tradepartner import ingest
    from tradepartner import ingest_maintain as maintain
    from tradepartner.progress import parse_fields, peak_rss_bytes
    from tradepartner.store.db import open_read_only
    from tradepartner.store.work_units import PER_CIK_STAGES

    settings = maintain_settings(root, spec)
    # The synthetic adapter keeps no per-CIK facts cache; its payloads are complete.
    ingest._cache_completeness = lambda source, ciks: ({}, {})  # type: ignore[assignment]
    _kill_hooks()
    source = make_source(settings, root, lambda: SEED_NIGHT)
    with open_read_only(settings) as conn:  # DuckDB loaded: a fixed cost, not the batch's
        conn.execute("SELECT count(*) FROM filing_index").fetchone()
    baseline = peak_rss_bytes()  # imports, settings, the adapter and DuckDB: no batch yet
    lines: list[str] = []
    started = clock_module.monotonic()
    try:
        result = maintain.run_maintain(
            settings,
            source,
            clock=lambda: datetime.now(UTC),  # later than the index phase's stamps
            stages=PER_CIK_STAGES,
            edges=_edges(),
            echo=lines.append,
        )
    finally:
        source.close()
    seconds = clock_module.monotonic() - started
    if result.status != "ok":
        raise SystemExit(f"maintain failed: {result.status}: {result.message}")
    peak = peak_rss_bytes()
    with open_read_only(settings) as conn:
        row = conn.execute(
            "SELECT message FROM ingestion_runs WHERE source = 'edgar_units' "
            "AND mode = 'maintain' AND run_id NOT IN (SELECT run_id FROM work_units) "
            "ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    return {
        "ciks": spec.ciks,
        "seconds": round(seconds, 2),
        "baseline_rss_bytes": baseline,
        "peak_rss_bytes": peak,
        "rss_growth_bytes": max(peak - baseline, 0),
        "batches": len(result.batches),
        "batch_peak_rss_bytes": [o.peak_rss_bytes for o in result.batches],
        "lock_seconds_max": max((o.lock_seconds for o in result.batches), default=0.0),
        "read_hold_max": max((max(o.read_holds, default=0.0) for o in result.batches), default=0.0),
        "closing_fields": parse_fields(str(row[0])) if row else {},
        "lines": lines[-3:],
    }


def main(argv: Sequence[str] | None = None) -> int:
    """`generate` or `run` over a root, printing one JSON line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("generate", "run", "index", "maintain"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--ciks", type=int, required=True)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)
    spec = Spec(ciks=args.ciks, seed=args.seed)
    if args.command == "generate":
        out: dict[str, Any] = dict(generate(spec, args.root), digest=digest(args.root))
    elif args.command == "index":
        out = run_index(args.root, spec)
    elif args.command == "maintain":
        out = run_maintain(args.root, spec)
    else:
        out = run_seed(args.root, spec)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
