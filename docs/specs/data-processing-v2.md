# Spec: Data processing v2 (incremental, resumable, bounded, isolated, verifiable)

**Status:** Draft  ·  **Issue:** #4035  ·  **Related:** [data-foundation spec](data-foundation.md) (req 1, req 9, the 2026-10-30 incremental-index amendment #2629 and its owner decisions, the 2026-11-01 statement-backfill amendment #2826), #4028, #4027, #4016, #4023, #4029/#4030, #4032, #3888, #3968

## Problem & why now

The owner, 2026-12-05: "The way we process data has been an absolute nightmare. We literally cannot proceed with anything in the application." The `--rebuild-index` seed of 2026-12-03..05 took five attempts and about a day. Its final pass rebuilds the master, classifications, facts and statements for about 58k CIKs in one process and one write transaction. It reached 22 GB RSS on a 16 GB Mac, filled swap toward a full disk, and died in `_refiled` with nothing of the final pass committed (#4028). One global fingerprint keeps every EDGAR read closed until that pass finishes (#4029).

The five principles below are binding (owner, #4035).

| # | Principle |
|---|---|
| P1 | **Incremental by default:** unchanged companies are not reprocessed. |
| P2 | **Resumable:** interruptions lose minutes of work, not hours. |
| P3 | **Resource bounded:** predictable memory and disk use. |
| P4 | **Operationally isolated:** historical maintenance never prevents daily trading. |
| P5 | **Independently verifiable:** completed parts of the dataset are usable without waiting for unrelated parts. |

### Where today's EDGAR pipeline breaks them (main at 2dab2a02)

Lines are in `src/tradepartner/ingest.py` unless a file is named.

| Path | Breaks | Where | What |
|---|---|---|---|
| Seed, quarter chunks | P1 | 3347, 3361-3367 | Resume skips committed quarters only while the global fingerprint is unchanged, so any rule change restarts at 1993Q1. |
| Seed, `prepare_final` | P2, P3 | 3430-3451; 1630, 1652; 5605, 5630-5654 | One fetch pass covers every issuer CIK. `_Recorded._answers` keeps every answer for the whole run. `_build_filings` collects every CIK's `FactRecord`s into one list (5630-5633). Memory grows with the store, not with the work. A kill loses the whole pass (2.5 h+ on 12-05). |
| Seed, `write_final` | P1, P2, P3, P4 | 3453-3480, run by `_run_source` 1459-1471 | The build and every table write run in one `open_for_write` transaction. That holds DuckDB's file lock, which also shuts out readers in other processes, for hours. It rebuilds every CIK whatever the chunks added, and nothing commits until the end. |
| Build under the lock | P3, P4 | 5228 (`_build_filings` inside `work`); 5221-5227, 5235, 5352, 5356 | The master, facts and statement builds run under the write lock. Four reads load the whole store on every call: `stored_snapshot_history` (`store/master.py` 2425) loads every row and then filters; `SELECT DISTINCT cik FROM securities`; `underived_as_of` and `stored_underived` (`store/retraction.py` 249-253, 398-406) load all of `securities` and `listings` into polars. |
| `_build_filings` | P1, P3 | 5605, 5618-5623, 5638-5654, 5659 | `build_master`, `build_chains`, the statement and events fetches and `fact_rows` cover every issuer CIK. `statement_facts` re-opens the bulk zip for each CIK (`edgar_source.py` 5824, #4027). |
| `_ingest_filings` | P2 | 5281-5291, 5301-5320, 5325-5345, 5349-5359 | Five tables, statements, events, the Form 4 backfill and `master_underived` share one transaction, so one failing step rolls back all of them. |
| `_add_rows` / `_refiled` | P3 | 8502-8545, 8603, 8609-8700 | #4032 loads stored history 100 securities at a time (8545). But `rows`, every built fact, is still fully in memory, and `_refiled` is pure Python on one core. |
| Nightly gate | P4, P5 | `_index_gate_conn` 1850-1870; 3073, 3248 | One string match on one global hash. Any rule change, or a partial seed newer than the last `ok` row (1862-1869), refuses all EDGAR work until a full seed finishes. No company is usable on its own. |
| Nightly session | P4 | 1095, 1117, 1119-1131 | A `LOCKED` EDGAR result `break`s the source loop, so that evening's Alpaca prices, FRED and 13D are never attempted. |
| Statement backfill | P1, P5 | 3531-3591 | It is chunked and resumable, which is good. But a non-additive change refuses and names `--rebuild-index` (3559-3564). A resume under another tag digest refuses (3584-3589). The nightly gate stays shut until the last chunk. |
| `store/build_fingerprint.py` | P1, P5 | 30, 41-79, 183-207 | One hash covers every builder's settings, nine cache versions, one `BUILD_RULES_VERSION` and `EDGAR_SCHEMA_VERSION`. A change to the events form list invalidates master, facts and statements alike. |
| SEC forms chunk and lock | P2, P4, P5 | 5011-5045, 5040, 5108-5186 | The `flock` is held across the whole fetch and write. `ingest_sec_forms` writes everything since `events.sec_forms_backfill_start` in one transaction. A run that finds the lock held returns **`ok`** with 0 rows (5040), so health cannot see the skip. The 13D scan starts at the backfill start every night (#3888). |
| DuckDB settings | P3 | `config_data.py` 82 | `store.memory_limit` defaults to `None`, which is DuckDB's 80% of RAM, and there is no temp-directory cap. |

## Users & usage

- **Scheduled jobs.** The 18:30 ET `ingest` and the 08:05 ET `paper run` run as today. They get the store within their existing waits, whatever maintenance is doing.
- **Maintenance.** `tradepartner maintain` is a new resumable command for a seed, a rules roll-out, a statement or SEC-forms backfill, or a repair. It works through a queue of small batches. The orchestrator runs it unattended. It pauses itself in quiet intervals and stops cleanly at the disk floor, and a rerun continues where it stopped.
- **Readers.** `health`, the desk pack and the dashboard can ask which companies are complete at which rules.

## Requirements

1. **Unit of work.** EDGAR processing is a set of units `(stage, key)`:
   - per-CIK stages are keyed by the 10-digit CIK;
   - the `index` stage is keyed by quarter (`2026Q4`);
   - SEC-forms stages are keyed by quarter or by subject CIK (stage table);
   - one `cross` unit (`all`) holds the cross-CIK reports.
2. **Ledger.** Every committed unit has one `work_units` row. The row is written in the same transaction as the unit's table rows, so a unit commits with its rows or not at all.
3. **Digests replace the global fingerprint.** A unit is **current** when its row has `status = 'done'`, its `input_digest` equals the digest computed now, and its `rules_digest` equals its stage's digest now. Otherwise it is **stale** (a row exists) or **pending** (no row).
   - Only stale and pending units are processed (P1).
   - A rule change makes only its own stage's units stale, plus the per-CIK stages downstream of `master` when it is the master's rule. It never forces a seed.
4. **Coupled batches.** A batch is a set of **coupling components**, not a CIK range. Two CIKs are coupled, transitively, when any of these holds:
   - a `master.chains` pair or a stored `successor_chains` pair;
   - a shared ticker in the stored snapshot history or listings, **only where one CIK's span ends and the other's starts within `master.snapshot_relisting_lag_days`**, the window in which the builders compare them;
   - a co-registrant accession: an issuer-form accession listed under two or more CIKs in `filing_index`, read by `store/filing_index.ciks_by_accession`. FSN co-registrants are exactly these, since an FSN accession's CIKs are those that list it;
   - a benchmark ticker's CIK.

   `store/coupling.py` computes the components by SQL, once per `maintain` run and once per nightly. Components larger than the batch limit are processed alone. DP4c reports the largest component on the clone. If any component exceeds 500 CIKs, it is a stop for the orchestrator before DP5 merges. A batch builds every CIK of its components, all of their stale stages, so the build sees the same coupled inputs a full build sees.
5. **Build outside the lock.**
   - **Prepare.** A batch's fetch, statement and event parsing, and build run in `prepare`. Store reads go through per-call read-only connections (the `_IndexReadProxy` pattern), each held ≤ 5 s (req 7), never one connection held for the build. Every read is keyed to the batch's CIKs: snapshot history, `securities` CIKs, underived (req 6) and rename changes. The build produces rows with no `ingested_at` yet. A fresh adapter wrapper (`_Recorded`) is used per batch and dropped after the commit.
   - **Write.** Under the write lock, the batch checks that the store's writer version and index snapshot id are the ones its prepare read (the `_IndexConflict` check). If either moved, it releases the lock and rebuilds. It then reads the clock, which must be later than the latest `ingested_at` of the batch's keys. It stamps that clock as `ingested_at` on the built rows and as `known_at`/`ingested_at` on the `_refiled` re-inserts, so the back-dating check (8692-8693) holds. Then it diffs, inserts, and writes its ledger rows and one `ingestion_runs` row. No cache is read or parsed under the lock.
6. **`master_underived` per CIK.** A batch writes underived rows for its own CIKs under its run id. It also writes one row per covered CIK in a new append-only table, `underived_checks(run_id, cik, checked_at)`, so coverage is kept even when a CIK has nothing underived. `underived_as_of(t)` changes to take, for each CIK, the rows of its latest check before t: either the latest `edgar` `ok`/`retracted` run, or the latest `underived_checks` row, whichever is later. It never copies the whole set per batch. `master-retract` and health's `underived_master_rows` read it unchanged.
7. **Lock holds are bounded before they happen.**
   - **Sizing.** A batch is sized before it runs, from predicted rows: the stored rows per CIK in `facts`, `statement_facts` and `filing_index`. It is capped at `maintenance.batch_max_rows` (default 2M predicted rows) and `maintenance.batch_ciks` (default 200).
   - **Measuring.** Each batch records its write-lock hold and every read-connection hold. If a write hold exceeds `maintenance.batch_max_lock_seconds` (default 30), the next batch's row cap halves (floor: one component). The cap recovers by doubling after 5 batches under half the limit.
   - **Short reads.** Each read-connection hold in maintenance is at most 5 s. The staleness scan reads in CIK slices to stay under that.
8. **Yielding.** Between batches, maintenance holds no connection. It does not start a batch in either case:
   - inside a quiet interval, from `backtest.quiet.in_quiet_interval`: `lab.quiet_intervals`, whose default 16:00-21:00 ET covers the 18:30 ingest, plus the paper interval. One definition serves the lab and maintenance.
   - while a **waiter file** names a live pid. `store.db.open_for_write` and `open_read_only(retry=True)` write `<store>.waiters/<pid>` when they start waiting on a lock and remove it when they get the lock or give up.
9. **Daily paths do not wait on EDGAR.**
   - **Order.** The session order stays `edgar`, `alpaca`, FRED, `sec_forms`, so prices still see tonight's listings and delistings.
   - **Never stopped.** A `LOCKED`, `failed` or budget-stopped EDGAR source no longer stops the sources after it. Each acquires the store itself.
   - **Bounded.** The EDGAR nightly is bounded by req 10, so prices start by 18:50 ET plus the fetch time.
   - **No completeness precondition.** No price, FRED or paper path reads `work_units` as a precondition.
   - **Assets unchanged.** The `_ingest_assets` gate (all sources `ok`, 1126) is unchanged.
10. **The nightly is bounded and leaves the rest to maintenance.**
    - It processes tonight's touched CIKs (the #2629 touched rules, unchanged), then other stale units in priority order (req 11), until `ingest.edgar_nightly_max_minutes`: 20, or 60 on a settle or FSN night. These are the owner-decision-7 targets, unchanged.
    - Touched units left over when time runs out stay stale through their input digest, so no cursor is needed. `maintain` picks them up after the quiet interval.
    - **The fingerprint gate is removed** (owner question 2). The nightly refuses only when the store has no committed `index` quarter.
11. **Priority order**: the components of tonight's touched CIKs, then those of CIKs with stored prices (`priced_ciks`), then every other issuer CIK, delisted ones included, in CIK order.
12. **Resource budgets.**
    - **DuckDB caps.** Every connection of `maintain` and of the EDGAR units path (`ingest_units.py`, the nightly's EDGAR batches) sets `memory_limit = maintenance.duckdb_memory_limit` (default `2GB`), `threads = maintenance.duckdb_threads` (default 4) and `max_temp_directory_size = maintenance.duckdb_temp_limit` (default `2GB`). `store.memory_limit` for every other connection, including the price, FRED and paper paths, is unchanged, so a temp cap can never fail a daily query.
    - **Disk floor.** Before each batch, maintenance reads free disk. Below `ingest.min_free_disk_gb + maintenance.disk_headroom_gb` (5 + 2 GB), it stops with status `paused_disk` and writes no partial row. A rerun resumes.
13. **Completeness is queryable.**
    - **Reads.** `store/work_units.py` exposes `unit_status(conn, stage)` (key; state current, stale, pending, failed or fenced; rules_digest; committed_at), `complete_ciks(conn, stages)` and `census(conn)`.
    - **Reports.** `health` prints one `edgar_units` line per stage. The desk pack marks a name whose `master`, `facts` or `statements` unit is not current.
    - **Not point-in-time.** These are current-state reads with no `known_at`. A boundary test pins that `backtest/`, `universe.py` and signal modules never import `store.work_units`.
14. **SEC forms in units.** `(sec_forms_13d, quarter)` and `(form4, quarter)` units cover the quarter's filings for the subjects known when the unit ran.
    - **New subjects.** A CIK that becomes a subject later gets a `(sec_forms_subject, cik)` unit: an additive pass over its quarters. The subject set is never part of a quarter's digest.
    - **Order and cursor.** The backfill runs newest quarter first, one quarter per batch, under req 8. The nightly 13D scan reads only units not yet current, which is #3888's cursor.
    - **Lease.** The `flock` becomes a per-stage single-runner lease held for one batch. A run that finds it held records `skipped`, not `ok`.
15. **Rollback.**
    - **The flag.** `edgar.units_enabled` (default `false` until DP6e, then `true`) selects v2 or today's path.
    - **Making flag-off possible.** When every derived unit is current at the stage digests that today's global fingerprint corresponds to, v2 writes a legacy-compatible `ok` `edgar_index` row (with `rule_fingerprint`), so flag-off finds an open gate.
    - **The cost otherwise.** Flag-off with units still stale returns to today's closed-gate state, needing `--rebuild-index`.
    - **Stopping is the operational rollback.** `maintain` is its own command, so it stops by not being run, with no code change.

## Stages, inputs and rules

| Stage | Key | Writes | Input digest (per key) | Rules digest |
|---|---|---|---|---|
| `index` | quarter | `filing_index`, `edgar_filers`, `edgar_index_files` | the settled quarter file's sha256, or its listed daily files' (path, last_modified, size) | `index_first_year`, `index_settle_days`, `master.issuer_forms`, `events.sec_forms`, `STAMPS_LAYOUT`, `INDEX_RULES_VERSION` |
| `master` | CIK | `securities`, `listings`, `delistings`, `classifications`, the CIK's `master_underived` and snapshot sightings | the **contents** of the CIK's `filing_index` rows (accession, known_at, form, listed_on), not the index units' digests; the submissions cache file's (path, mtime, size); the CIK's snapshot entries; its per-name list entries; its failure-store entries; the clock-derived values the #2629 touched rules name (settled quarters in its span, the FSN lag start, its unread-run count) | the master keys of `HASHED_SETTINGS_KEYS` (including `benchmarks`), `COVER_VERSION`, `HEADER_VERSION`, `DELISTING_VERSION`, `DELISTING_HTML_VERSION`, `FSN_VERSION`, `FILENAME_VERSION`, `MASTER_RULES_VERSION`, `EDGAR_SCHEMA_VERSION` |
| `facts` | CIK | `facts` | the bulk companyfacts member's (CRC-32, size) from the zip's central directory, or the API cache file's (path, mtime, size); the CIK's `master` unit digests | `class_member_*`, `dead_class_filings`, `lettered_member_max_minor_share`, `PARSER_VERSION`, `FACTS_RULES_VERSION`, `EDGAR_SCHEMA_VERSION`, plus the master rules digest |
| `statements` | CIK | `statement_facts` | the statement cache file's (path, mtime, size); the CIK's stamps file's (path, mtime, size); its `master` unit digests | `statement_*` keys, `STATEMENT_VERSION`, `EDGAR_SCHEMA_VERSION`, plus the master rules digest |
| `events` | CIK | `filing_events` | the submissions cache file's (path, mtime, size); its `master` unit digests | `filing_events_enabled`, `event_forms`, `EVENTS_RULES_VERSION`, `EDGAR_SCHEMA_VERSION`, plus the master rules digest |
| `sec_forms_13d`, `form4` | quarter | `sec_forms` rows | the quarter's index rows of those forms (accession, known_at) | `events.sec_forms*` and the `events.form4_*` keys, `SEC_FORMS_RULES_VERSION` |
| `sec_forms_subject` | CIK | `sec_forms` rows | the CIK's 13D/Form 4 index rows | as above |
| `cross` | `all` | none: the chain-candidate, unmatched-name and missing-benchmark clauses, on the `edgar_units` row that closes each `maintain` run or nightly (health reads them from the latest such row or `edgar` row); `chain_candidates` reads the stored listings and `filing_index` by query, not the in-memory build | the set of `master` (key, input_digest) rows | `master.chain_*` keys, `benchmarks`, `CROSS_RULES_VERSION` |

Decisions:
- **Every hashed key belongs to a stage.** A test pins two things: every key of `HASHED_SETTINGS_KEYS` is in at least one stage's list, and every `CACHE_VERSION_NAMES` entry is in one. The `events.form4_*` keys, which are excluded from the global hash, enter only the SEC-forms stages. The global `build_fingerprint` stays for the rollback row (req 15).
- **`BUILD_RULES_VERSION` splits** into the per-stage `*_RULES_VERSION` constants, all starting at 13. A builder PR bumps only its stage's constant, and quant-auditor checks it, as for `BUILD_RULES_VERSION` today.
- **Propagation.** `facts`, `statements` and `events` include their CIK's `master` digests and the master rules digest, so redoing a master makes them stale. `master` reads the CIK's index row **contents**: an `index` rules change (for example `events.sec_forms`) re-reads quarters, but marks a master stale only where the rows actually changed. `events.event_forms` reaches only `events` units.
- **The staleness scan uses no content hashing of caches.** It runs one `GROUP BY cik` over `filing_index` (`md5(string_agg(...))` in DuckDB, in CIK slices). It reads each bulk zip's central directory once. It takes one `stat` per cache file, about 4 × 58k calls. It never decompresses a member or loads a table row into Python. Target: ≤ 60 s and ≤ 1 GB RSS on the production clone, measured in DP3 and DP6e.
- **The scan never misses work.** On the 100-day incremental fixture, the stale set contains every CIK `touched_ciks()` names, every night. On a night with no input change, it contains nothing outside touched ∪ rotation.
- **Failed and fenced units.** A unit-level failure (#3822 item failures, #3550 fences) is recorded `failed` or `fenced` with `last_error`, and its stored rows stay. A `failed` unit retries after `2^attempts` nights, capped at 7. A `fenced` unit retries when its failure-store entries change, since they are in its digest.
- **Rotation drift (#2629)** is unchanged: it rebuilds a rotating share of current units read-only.

## Point in time

- **`known_at` semantics are unchanged.**
  - Rows carry the SEC acceptance, and `filed_on` revisions keep #2703's rule.
  - A batch's `ingested_at` is read under the lock and is later than the latest `ingested_at` of its keys (req 5).
  - All the stages of one component share one `ingested_at`.
- **What a reader sees while units are pending.**
  - Each CIK reads as its last committed batch, which is the build under that unit's rules.
  - A CIK is never half-written, because all its stages in a batch commit together.
  - A CIK that has never had a batch reads as absent, as before its first ingest today.
  - A stale CIK reads as its previous build.
  - Nothing is ever served with `known_at > t`, so a pending unit can make a read late, never look-ahead.
- **Survivorship.** The unit set is every issuer CIK in `filing_index`, delisted ones included. Priced CIKs come first (req 11), but none is skipped.
- **Reproducibility.** `registry.data_vintage` gains the per-stage digest census. A trial records the mix it read. Whether a confirmation may run on a mixed census is owner question 1.
- **Tests.**
  - **(a) Equality.** A store built in batches, with kills in between, is equal to one built by today's `--rebuild-index` on the same inputs:
    - every as-of read (`securities_as_of`, `listings_as_of`, `facts_as_of`, the statement and event reads, `universe_as_of`, `underived_as_of`) is equal at a grid of t;
    - every table whose `known_at` is an acceptance is equal row for row, with `ingested_at` excluded.

    Run-clock rows are compared on their natural key and values, with `known_at`/`ingested_at`/`recorded_at` excluded: `_refiled` re-inserts, `filed_on` revisions, snapshot sightings and underived rows. The fixture includes a chain pair, a reused ticker, a co-registrant FSN accession and a benchmark CIK, each split across the CIK-order boundary a naive batch would cut.
  - **(b) Pending CIKs.** `facts_as_of` and `universe_as_of` at t, over a store with some units pending, return a subset of the full build's answer at t, never a row with `known_at > t`.
  - **(c) Boundary.** `backtest/`, `universe.py` and signals never import `store.work_units` (req 13).

## Acceptance criteria (testable)

Numbers marked *clone* are measured on the orchestrator's copy of the production store. *Production* means the scheduled jobs on the real store after flag-on.

- [ ] **P1 incremental.**
  - With a current store and no input change, `maintain` processes 0 units and finishes in ≤ 2 min, the staleness scan included (clone).
  - With one stage's rules constant changed, only that stage's units and the units downstream of it are stale.
  - A change to `events.event_forms` makes 0 `master`, `facts` and `statements` units stale.
- [ ] **P2 resumable.**
  - After a SIGKILL at a random point, a rerun redoes at most one batch: no unit committed before the kill is processed again.
  - The final store passes test (a) against an uninterrupted run.
  - **Work lost on a kill is at most one batch: ≤ `maintenance.batch_max_seconds` (120 s) of prepare plus write.** Fetched SEC payloads stay in the on-disk caches.
  - Kill points: 3 seeded in PR CI, 10 on push to main, and 3 on the clone in DP6e.
- [ ] **P3 memory.**
  - **Peak RSS of `maintain` is ≤ 4 GB on a 16 GB machine (clone).** The nightly keeps owner decision 7's **1.5 GB**. DuckDB's own share is capped at 2 GB.
  - Peak RSS is recorded with `getrusage` on each batch's run row.
  - On the synthetic store, peak RSS at 4× CIKs is ≤ 1.15 × peak RSS at 1× (CI): memory follows the batch, not the store.
- [ ] **P3 disk.**
  - Transient disk is ≤ 2 GB above the net bytes of rows added (clone, and CI at scale). It is measured as the store directory (store, WAL) plus DuckDB's temp directory, sampled per batch.
  - `maintain` stops with `paused_disk` before free disk falls below 7 GB (the 5 GB floor plus 2 GB headroom). It never fails mid-batch for disk.
- [ ] **P2/P3 throughput.**
  - A full pass of every derived unit, the worst case of the migration, finishes on the clone in **≤ 12 h of running time**, quiet-interval pauses excluded, with caches warm from 12-05.
  - DP3 reports CIKs per hour at synthetic scale, and DP6e reports the clone figure.
  - If DP6e projects more than 12 h, the orchestrator posts the per-step profile on #4035 before flag-on.
- [ ] **P4 isolation (production, the 5 scheduled sessions after flag-on, with `maintain` left running):**
  - the 18:30 ET ingest's `alpaca` run row is `ok` and finished by **19:15 ET**, and its FRED row is `ok`;
  - the 08:05 ET `paper run` gets the store within **60 s** (its journal's start against the job time);
  - no scheduled job writes a `LOCKED` row;
  - no maintenance batch runs inside a quiet interval, and the longest write-lock hold is ≤ 30 s (from the batch run rows).

  **Trigger to stop:** any of these fails. The orchestrator then stops running `maintain` (req 15) and reports it.
- [ ] **P4 independence (fixture).** When EDGAR is `LOCKED`, `failed` or budget-stopped, `alpaca` and FRED still run and commit. There is one test per case.
- [ ] **P5 verifiable.**
  - With half the `facts` units pending, `complete_ciks(conn, ("master", "facts"))` returns exactly the other half.
  - `health` prints `edgar_units facts: N current at <digest>, S stale, P pending, F failed`.
  - The desk pack marks the pending names.
  - An as-of read for a complete CIK equals the full build's answer for it.
- [ ] **Migration (clone).** On the 12-05 state (last `edgar_index` row `partial`, cursor 2026Q4, fingerprint 77f2e29e), `maintain --adopt` writes only the ledger and rebuilds no table. A following `maintain` processes exactly the units the adoption report listed as stale or pending. No `--rebuild-index` is run.
- [ ] **Equality (fixture).** Test (a) holds with `edgar.units_enabled = true`. The #2629 100-day test and the data-foundation test "`master-retract` proposes the same rows" pass with the flag on.

## Out of scope

- Prices, FRED, Alpaca actions and paper or desk logic, beyond req 9 and the waiter file (req 8).
- New data sources or SEC forms, and changes to any builder's derivation rules.
- Moving the store off DuckDB or splitting the store file. The single-writer lock stays, and isolation comes from short holds and yielding.
- `master-retract`, `--restamp` and `--rebuild-classifications`. They stay full builds in one transaction, run as owner sittings with the scheduled jobs paused (runbook rule 5). Bringing them into units is a follow-up issue this PR opens.
- Parallel SEC fetching (#3888 item 3), the stamp-file cost (#3968) and the zip re-open (#4027). These are independent speedups the batches benefit from.
- The SSD move and the archive.

## Data / interfaces

**`work_units`.** The schema bump takes the next free version when DP4b merges. It is a state table like `edgar_filers`, not a fact table: no `known_at`, no trial reads it, and `registry.data_vintage` reads only its census. It is not EDGAR-derived, so `EDGAR_SCHEMA_VERSION` is unchanged.

```sql
CREATE TABLE work_units (
  stage         VARCHAR NOT NULL,      -- index | master | facts | statements | events | sec_forms_13d | form4 | sec_forms_subject | cross
  unit_key      VARCHAR NOT NULL,      -- 10-digit CIK, 'YYYYQn', or 'all'
  input_digest  VARCHAR NOT NULL,      -- 16 hex, or 'unknown' (adopted, req: Migration)
  rules_digest  VARCHAR NOT NULL,      -- 16 hex
  status        VARCHAR NOT NULL CHECK (status IN ('done', 'failed', 'fenced')),
  rows_written  BIGINT  NOT NULL,
  run_id        VARCHAR NOT NULL,      -- the batch's ingestion_runs id
  committed_at  TIMESTAMPTZ NOT NULL,
  attempts      INTEGER NOT NULL DEFAULT 1,
  last_error    VARCHAR,
  PRIMARY KEY (stage, unit_key)
);
```

A unit's row is replaced in place, in its batch's transaction. History lives on the `ingestion_runs` rows, one per batch:
- `source = 'edgar_units'`;
- `mode` is `maintain` or `session`;
- `status` is `partial`, `ok`, `paused_disk`, `paused_quiet`, `skipped` or `failed`;
- the message carries units by stage, peak RSS, write-lock and read holds in seconds, and temp bytes.

`health` and the nightly outcome readers learn `skipped`, `paused_disk` and `paused_quiet`. DP1 adds `skipped`; DP6 adds the paused statuses.

**Modules.**
- `store/work_units.py` (SQL readers plus pure functions): `stage_rules_digest`, `input_digests`, `classify`, `unit_status`, `complete_ciks`, `census`.
- `store/coupling.py`: `components(conn, ciks) -> list[frozenset[str]]`.
- `ingest_units.py`: one batch's prepare and write (req 5).
- `maintain.py`: the queue, priority order, yield loop, adoption and heartbeat.

**Commands.**
- `tradepartner maintain [--stage S ...] [--max-minutes N] [--adopt] [--dry-run]` prints one #4005 heartbeat line per batch: done/total, rate, ETA.
- `tradepartner data units [--stage S]` prints the census.
- With the flag on, the CLI routes `ingest --rebuild-index` to the `index` quarters followed by `maintain` over every CIK, and routes `--statement-backfill` to `maintain --stage statements`. The old functions are deleted in a follow-up once the flag has been on for 5 sessions.

**Config** (`config_data.py`, new `MaintenanceConfig`):
- `batch_ciks` 200;
- `batch_max_rows` 2,000,000;
- `batch_max_lock_seconds` 30;
- `batch_max_seconds` 120;
- `duckdb_memory_limit` "2GB";
- `duckdb_threads` 4;
- `duckdb_temp_limit` "2GB";
- `disk_headroom_gb` 2.

`ingest.edgar_nightly_max_minutes` (20, and `ingest.edgar_nightly_settle_max_minutes` 60) and `edgar.units_enabled` are new too. All of them are kept out of every digest: they are transport and budget settings, not derivation.

**The synthetic large-store benchmark** (`tests/bench/synthetic_store.py`, `tests/bench/test_processing_budget.py`):
- **Data.** The generator writes synthetic on-disk EDGAR caches, a companyfacts and submissions zip, and a seeded store, at 1× = 1,000 and 4× = 4,000 CIKs. Each CIK has 40 filings and about 400 facts, and the set includes coupled pairs. It is deterministic for a given seed.
- **Real adapter.** The test drives the real `EdgarFilingSource` in a cache-only mode over those files, so `_Recorded` and adapter state are measured, not a fixture source.
- **Checks.** It runs `maintain` in a subprocess and asserts the P3 ratio, the disk bound and the P2 kills.
- **When it runs.** `ci_scope` selects it whenever a PR touches a module it imports, and it runs on every push to main.
- **CI budget.** At most 6 min. DP3 reports the measured time, and shrinks the 1× size if it is over, keeping the 4:1 ratio.

**Migration (`maintain --adopt`, one-time and idempotent; no reseed).** It adopts only what the store proves.
1. **`index` quarters.** A quarter named by a `partial` `rebuild_index` row, or covered by the last `ok` row, is adopted `done` **only when that row's `rule_fingerprint` equals today's global hash**. Otherwise it is pending, and re-reading it costs about 55 s a quarter (#3968). On main, #4030 kept the hash byte-identical. So the 12-05 chunks (77f2e29e) are adopted if 77f2e29e is today's hash. The adoption report shows which case applies.
2. **Derived units.** The last `ok` row records no per-CIK cache state, and the 12-05 `prepare_final` refreshed the caches since. So every derived unit whose CIK has stored rows is adopted with `input_digest = 'unknown'`. It is stale, and its stored rows go on serving readers as the previous build. A CIK with no stored rows is pending. No version search is attempted: the global hash cannot tell which stage moved.
3. **Statement backfill rows** after the last `ok` row are reported, and they need no special case, because every `statements` unit is already stale.
4. **Consequence: the first `maintain` after adoption is one full pass of the derived stages.** It runs in batches: resumable, bounded and yielding, within the throughput criterion. Every later pass is incremental.
5. **Report first.** `--adopt --dry-run` prints counts per stage and status and writes nothing. The orchestrator posts them on #4035 before the real adoption.
6. **Disk for the clone.** The clone needs the store's size plus 7 GB free on the same disk. DP6e checks this before copying, and stops if the space is not there.

## Build tasks (phased; the first ones give relief fastest)

T-ids are assigned when the plan is written. Each task is one PR, class A (no task touches a class-B path), and size S or M (≤ ~400 lines).

**Phase 1: relief now, with no ledger.**
- **DP1: A locked or failed EDGAR never stops prices; SEC forms skips are visible.** (size S) · Files: `src/tradepartner/ingest.py` (session loop 1093-1140, 5040), `src/tradepartner/health.py` (the `skipped` status), `tests/test_ingest_session_order.py` · Tests: EDGAR `LOCKED`, `failed` and gate-refused each still commit alpaca and FRED rows; the order is unchanged; a held SEC-forms lock records `skipped`, and health reports it; `uv run pytest tests/test_ingest_session_order.py tests/test_ingest.py -k session` · Depends on: none · Review: quant-auditor, safety-reviewer.
- **DP2: Waiter files and the yield predicate.** (size M) · Files: `src/tradepartner/store/db.py`, `src/tradepartner/store/yielding.py` (new, pure: `may_start_batch(now, settings, waiters)` over `backtest.quiet`), `src/tradepartner/config_data.py` (`MaintenanceConfig`), `tests/store/test_yielding.py`, `tests/store/test_db_waiters.py` · Tests: a waiting writer and a retrying reader create their waiter files and remove them on success, timeout and exception; a dead pid's file is ignored and an old one removed; `may_start_batch` is false inside the paper and configured intervals and with a live waiter; DST boundaries; `uv run pytest tests/store/test_yielding.py tests/store/test_db_waiters.py` · Depends on: none · Review: quant-auditor, safety-reviewer.
- **DP3: Synthetic large-store benchmark and resource probes.** (size M) · Files: `tests/bench/synthetic_store.py`, `tests/bench/test_processing_budget.py`, `src/tradepartner/progress.py` (peak RSS, connection holds and temp bytes per phase) · Tests: the generator is deterministic; on main the benchmark **records** today's final pass at 1× and 4× (`xfail` on the ratio, with the numbers and the CI time in the PR); the probes write their fields on a run row; `uv run pytest tests/bench/test_processing_budget.py` · Depends on: none · Review: quant-auditor, safety-reviewer.

**Phase 2: the ledger and the batched final pass, which replace the stuck seed.**
- **DP4a: Per-stage rules digests.** (size S) · Files: `src/tradepartner/store/build_fingerprint.py`, `tests/store/test_build_fingerprint.py` · Tests: every hashed key and cache version belongs to a stage; the global hash on main is byte-identical (pinned); a change to one stage's key moves only that stage's digest and the digests downstream of it; `events.event_forms` moves only `events`; `uv run pytest tests/store/test_build_fingerprint.py` · Depends on: none · Review: quant-auditor.
- **DP4b: The `work_units` table and the staleness scan.** (size M) · Files: `src/tradepartner/store/schema.py`, `src/tradepartner/store/work_units.py`, `tests/store/test_work_units.py`, `tests/lookahead/test_work_units_boundary.py` · Tests: the migration; `classify`; the stale set ⊇ touched on every night of the 100-day fixture, and ⊆ touched ∪ rotation on a no-change night; the scan reads no member bytes (a zip whose members raise on read); scan reads stay under 5 s per slice; boundary test (c); `uv run pytest tests/store/test_work_units.py tests/lookahead/test_work_units_boundary.py` · Depends on: DP4a · Review: quant-auditor.
- **DP4c: Coupling components.** (size S) · Files: `src/tradepartner/store/coupling.py` (reads `store/filing_index.ciks_by_accession`, unchanged), `tests/store/test_coupling.py` · Tests: chain pairs, reused tickers inside the relisting window (and not outside it), co-registrant accessions and benchmark CIKs each join a component; transitivity; an oversized component stands alone; the largest component size is reported; `uv run pytest tests/store/test_coupling.py` · Depends on: none · Review: quant-auditor.
- **DP4d: Keyed store reads and per-CIK underived.** (size M) · Files: `src/tradepartner/store/schema.py` (`underived_checks`; the next free version, so DP4b and DP4d bump in merge order), `src/tradepartner/store/retraction.py`, `src/tradepartner/store/master.py` (`stored_snapshot_history` with a CIK filter pushed into SQL; `chain_candidates` from stored listings), `tests/store/test_retraction_units.py` · Tests: `underived_as_of(t)` takes each CIK's latest check across `edgar` runs and `underived_checks` rows, at a grid of past t, including a CIK whose batch found nothing underived; the keyed reads equal the filtered full reads; `master-retract` proposes the same rows; RSS of a keyed read is flat in store size; `uv run pytest tests/store/test_retraction_units.py tests/store/test_retraction.py` · Depends on: none · Review: quant-auditor.
- **DP5: One batch: build outside the lock, write under it.** (size M) · Files: `src/tradepartner/ingest_units.py` (new: prepare through per-call read-only connections with keyed reads, statement and event records parsed in prepare and handed to the writers' row-level functions, a per-batch `_Recorded`, the stamping at write, the writer-version check, the ledger rows; it calls `ingest`'s builders and row writers without editing `ingest.py`), `tests/test_ingest_units_batches.py` · Tests: equality (a), including the coupled cases; a moved writer version rebuilds the batch; SIGKILL mid-batch and at a boundary, then a rerun, redoes ≤ 1 batch; `ingested_at` stays monotonic with a concurrent nightly; the predicted-row sizing and the halving; `paused_disk` writes no partial row; no-look-ahead (b); `uv run pytest tests/test_ingest_units_batches.py` · Depends on: DP4b, DP4c, DP4d · Review: quant-auditor, safety-reviewer.
- **DP6: `maintain`, `data units` and `--adopt`.** (size M) · Files: `src/tradepartner/maintain.py`, `src/tradepartner/cli.py` (the commands, and the flag-on routing of `--rebuild-index` and `--statement-backfill`), `tests/test_maintain.py` · Tests: the priority order; it yields between batches when a waiter appears and inside a quiet interval; adoption follows Migration 1-3, including a partial seed newer than the last `ok` row and a mismatched index fingerprint; `--adopt --dry-run` writes nothing and a second `--adopt` changes nothing; the legacy-compatible `ok` row once all units are current (req 15); the DP3 benchmark passes the P3 ratio and the P2 kills (`xfail` removed); `uv run pytest tests/test_maintain.py tests/bench/test_processing_budget.py` · Depends on: DP2, DP3, DP5 · Review: quant-auditor, safety-reviewer.
- **DP6e: Evidence on the clone (an orchestrator step, not a PR).** The disk check; the `--adopt --dry-run` census posted on #4035; `maintain` run to completion with peak RSS, transient disk, longest holds, CIKs per hour and 3 kill-resumes, each checked against the numbers above; then `edgar.units_enabled = true`, and the P4 five-session watch. · Depends on: DP6.

**Phase 3: the nightly, completeness and SEC forms.**
- **DP7: The nightly reads the ledger and is time-bounded; the gate goes.** (size M) · Files: `src/tradepartner/ingest.py` (`_index_gate_conn`, `_prepare_indexed_filings`, `_write_indexed_filings`, the budget), `tests/test_ingest_nightly_units.py` · Tests: a rules change no longer refuses the nightly; touched components are processed at the new digest and the rest are left for `maintain`; the 20/60-min budget stops between batches; the #2629 100-day equality test passes with the flag on; flag off gives main's behaviour; `uv run pytest tests/test_ingest_nightly_units.py tests/lookahead/test_incremental_edgar.py` · Depends on: DP1, DP6, and owner question 2 · Review: quant-auditor, safety-reviewer.
- **DP8: Completeness for health, the data vintage and the desk.** (size M) · Files: `src/tradepartner/health.py` (`edgar_units`), `src/tradepartner/store/registry.py` (the census in `data_vintage`), `src/tradepartner/picks/pack.py` (the not-current marker; not a class-B path), `tests/test_health_units.py`, `tests/picks/test_pack_units.py` · Tests: the P5 criterion; the census lands on a trial row; every as-of read is unchanged (pinned); the pack marker carries no free text from filings; `uv run pytest tests/test_health_units.py tests/picks/test_pack_units.py` · Depends on: DP4b, DP1 (`health.py`) · Review: quant-auditor, safety-reviewer.
- **DP9: SEC forms in units.** (size M) · Files: `src/tradepartner/ingest.py` (`_with_sec_forms_lock`, `_ingest_13d_chunk`, `ingest_sec_forms`), `tests/test_sec_forms_units.py` · Tests: the backfill commits one quarter per batch and resumes after a kill; a new subject gets an additive `sec_forms_subject` unit and makes no quarter stale; the nightly 13D scan reads only units not yet current; the lease is held for one batch; the rows equal main's on the fixture; `uv run pytest tests/test_sec_forms_units.py tests/test_ingest.py -k sec_forms` · Depends on: DP7 (the `ingest.py` chain); coordinate with #3888 (team `sec-throttle-k7`), which this subsumes if it has not merged · Review: quant-auditor, safety-reviewer.

**Lanes and shape.**
- `ingest.py` is edited by one declared chain of three tasks, DP1 → DP7 → DP9 (plan-shape rule 1). DP5 puts the batch logic in the new `ingest_units.py` so that `ingest.py` is not a fourth.
- `health.py` is edited by DP1 → DP8, in that order.
- `schema.py` is edited by DP4b and DP4d, each taking the next free version: whichever merges second merges main first (plan-shape rule 3).
- `ingest_units.py` repeats `_ingest_filings`' write order (5235-5359); equality test (a) with the flag on guards drift and stays in DP5's and DP7's test lists.
- By hand, the longest chain is DP4a → DP4b → DP5 → DP6 → DP7 → DP9: 6 PRs, at the rule-2 bound, because the nightly and SEC forms need the driver.
- Depth 1 holds DP1, DP2, DP3, DP4a, DP4c and DP4d.
- The plan reruns `team.py graph` and records the numbers.

**In-flight work.**
- #4028 (team s4028) owns `_refiled` and `_add_rows` memory. DP5 builds on what it merges and does not redo it.
- The stuck 12-05 seed is **not** restarted; DP6e replaces it.

## Risks & domain checks

- **Look-ahead.** `known_at` is unchanged, batch `ingested_at` is monotonic, and tests (a) to (c) cover it. quant-auditor reviews every task.
- **Cross-CIK coupling.** It is handled by coupled batches (req 4) and the coupled cases in test (a). A coupling kind the graph misses shows up as rotation drift and in the monthly `--rebuild-index --dry-run` on a copy, which stays.
- **A digest that misses an input makes a unit falsely current.** Three guards cover it: the touched-superset test (DP4b), rotation drift, and the monthly dry run. A cache file rewritten with the same size and mtime is the residual case. The adapter writes caches atomically with a fresh mtime, and DP4b pins that.
- **Owner decisions changed.** Removing the gate reverses #2629 owner decision 5 (owner question 2). Decision 7's nightly targets (20/60 min, 1.5 GB) are kept.
- **Waiter files left by a crash.** A dead pid's file is ignored, and files older than `store.writer_lock_retry_seconds` are removed.
- **Order path and LLM inputs.** No class-B file is touched. The desk-pack marker (DP8) is a fixed token from code, never filing text. safety-reviewer runs on the tasks whose paths `SAFETY_PREFIXES` lists. Secrets are not touched.

## Open questions

The technical calls are decided above: unit granularity, coupled batches, budgets, the yield mechanism, conservative adoption, stage boundaries, priority order, and the nightly's handling of new CIKs (its touched set, then `maintain`). Two questions are the owner's:

1. **Mixed rules while a roll-out is in progress (data meaning).** After a rules change, and through the first post-adoption pass, some companies hold rows built under the previous rules until `maintain` reaches them, within the 12-h full-pass bound.
   - *Recommended:* the desk, paper and research campaigns read every company's last complete build, and the desk pack marks the stale ones. A **trial-registry confirmation** refuses to run until every unit of the stages it reads is current at one rules digest. Its data vintage records the census either way.
   - *The alternative:* hide stale companies from every reader until they are rebuilt, which shrinks the universe for those hours.
2. **Reverse #2629 owner decision 5 (your earlier decision).** Decision 5 says that on a fingerprint mismatch EDGAR "fails and names `--rebuild-index`; it never rebuilds unasked."
   - *Recommended:* replace it with "a rules change makes only its stage's units stale; the nightly and `maintain` rebuild them in bounded batches unasked, and health shows the census." That is principle 1 applied to the rule.
   - *Keeping decision 5* means every rule change still waits for an owner-started `maintain`. That is still batched and resumable, but nothing moves until you start it.

## Amendment 2026-12-05: Form 25 rules reach history by a scoped backfill (#4104, #4114)

This is a one-time exception to the rule that a builder change bumps its rules version (data-foundation; Decisions above: "a builder PR bumps only its stage's constant"). It does not widen this spec's scope: the #4104 and #4114 rules are built under those issues, not here.

**Decision.** #4104's Form 25 class rule (the one equity class on the exchange) and #4114's paired 8-A transfer listings ship with **no** `BUILD_RULES_VERSION` or `MASTER_RULES_VERSION` bump, and `TRANSFER_8A_VERSION` stays out of `CACHE_VERSION_NAMES`. Stored history gets their rows from `uv run python -m tradepartner.ingest_delisting_backfill`, run in batches.

The exception ends when DP6e sets `edgar.units_enabled = true` and the first post-adoption pass has made every `master` unit current. That pass rebuilds every CIK under the #4104 and #4114 rules, the left-out cases included. From then on, a Form 25, delistings or 8-A transfer rule change bumps `MASTER_RULES_VERSION`. If the flag is turned off again (req 15), such a change bumps and rebuilds; it does not reopen this exception. `ingest_delisting_backfill` is deleted with the old `--rebuild-index` functions (Commands).

DP4a adds `TRANSFER_8A_VERSION` to `CACHE_VERSION_NAMES` and to the `master` rules digest. It also adds the CIK's `transfer_8a` cache files (path, mtime, size) to the `master` input digest, so an 8-A parser bump makes the unit stale under v2. DP4a's "every cache version belongs to a stage" test covers it.

**Why.** On 2026-12-05 the bump's `--rebuild-index` was timed on a copy of the production store, with the full EDGAR cache cloned:

| Phase | Wall time | Peak memory | Kill and resume |
|---|---|---|---|
| Index quarters (136) | about 25 min | 2.9 GB (7.1 GB on a first attempt that stopped at the archive disk floor) | yes: killed at quarter 118, the rerun started at the next uncommitted quarter |
| Full master build | killed after 7 min, unfinished | 4.6 GB, then the machine's swap reached 18.7 of 19.5 GB and the process was paged out | no: one in-memory pass |

The 2026-12-04 production rebuild ran 17.5 hours and logged no `ok` row. The rebuild fails this spec's principles: work should take minutes, use bounded memory, and stay isolated from daily trading. Its row diff could not be measured because it never finished.

**The rules only add rows.**
- The #4104 class rule runs only where the existing rules resolve nothing (`tests/store/test_form25_sole_equity.py`), so no stored `delistings` row changes.
- #4114's transfer listings are new keys.
- The Q-symbol and superseded-snapshot ends that #4104 adds are derived on read (`listing_ends_as_of`) and are not stored.
- A stored row that is wrong goes through the repair path (ADR #3275), never through this backfill.

**What the backfill covers.**
- **Delistings.** Each batch selects Form 25/25-NSE accessions that have no `delistings` row, first for CIKs with a live listing and then for any CIK with a listing.
- **Transfers.** A separate pass selects stored Form 25s that have a nearby 8-A, for the transfer listings.
- **Successor CIKs.** A CIK with a `<cik>@<date>` successor id gets its own master build, scoped to that CIK the way a `maintain` batch scopes it. That build supplies the successions the CIK's Form 25s resolve against.
- **Left out.** A Form 25 is named in the batch output as `left_out` when the scoped build and the store disagree on an id known at its acceptance, or when the fetch pass fenced its CIK.
- **Failures.** A batch with a failed document read writes nothing.

A delisting row's `known_at` is the Form 25's acceptance. A transfer listing's `known_at` is the later of the Form 25's and the paired 8-A's acceptance, as in the nightly build. `ingested_at` is the batch's clock.

**Acceptance.**

These hold on the copy and are pinned by `tests/test_ingest_delisting_backfill.py`:
- **One transaction per batch.** Each batch commits its rows and one `ingestion_runs` row (`source = 'edgar_delisting_backfill'`, chunk cursor = the batch's last accession).
- **Resume.** A kill redoes at most the batch in flight; `--after` resumes.
- **Idempotent.** A second run adds 0 rows.
- **Bounded.** Each batch takes about 30 s, its write-lock hold is ≤ 30 s, and its peak RSS is ≤ 2 GB (measured 1.54 GB).

The backfill does not yet yield to waiter files or quiet intervals. The orchestrator runs it as one sitting while no scheduled job is due: outside `lab.quiet_intervals` (16:00-21:00 ET, which covers the 18:30 ingest) and the paper interval. The sitting finishes before the next trial-registry confirmation. That sitting's `ingestion_runs` rows record when the store reached the #4104/#4114 rules.

After the production run, one query shows no Form 25/25-NSE accession without a `delistings` row, other than those the batch output names under `unmatched`, `left_out` and `skipped` (the adapter's own skips).

On the 2026-12-05 copy:
- 15 `delistings` rows and 125 transfer listings were added.
- Of the 52 successor-CIK Form 25s:
  - 20 resolve. All 20 were already stored, and they add 3 transfer listings.
  - 11 are left out. All 11 also fail to match when not left out.
  - 21 resolve to no class under either rule set: notes, guarantees, warrants, units, rights, and six common-stock titles listed on #4179.

Until the exception ends, drift on the `left_out` CIKs, and on CIKs the backfill has not yet reached, is expected. It is listed separately in the drift report.

**Cache version.** The `transfer_8a` cache path carries `TRANSFER_8A_VERSION` (`transfer_8a/v{N}/`), so a parser bump never reads an old result. Until the exception ends, such a bump re-runs `ingest_delisting_backfill --transfers`.

**Guard.** Until the exception ends, quant-auditor checks any PR that changes Form 25, delistings or 8-A transfer derivation. The PR either bumps the rules version, or ships its own spec amendment naming a scoped backfill, with timing evidence from a copy. A backfill is never the default. After the exception ends, the guard is the ordinary stage-constant bump.
