# Runbook: named data releases

For the post-T162 sequence of releases and paper-window handoff, use the [one data sitting run sheet](data-sitting.md).

Owner-run, on the real store. Agents never change the owner's store. Plan task T140 ([#1325](https://github.com/josejuarez96/tradepartner/issues/1325), plan amendment [#1319](https://github.com/josejuarez96/tradepartner/issues/1319)). The owner accepted the policy on [#1303](https://github.com/josejuarez96/tradepartner/issues/1303).

The record of each release lives in the store, as `data_release` rows of the `owner_decisions` table. You write it with `uv run tradepartner decision data-release open | close | record` (plan task T140b, built; `store/registry.py`, `cli.py`). The hand-written `data/releases.toml` of the early releases is the legacy format: import it once with `decision data-release import-file` (see "The record").

## Why

A repair that changes stored rows changes what a backtest reads. The trials already run on those sessions then no longer describe the store. Two things follow:

- **Sweeps go stale.** A trial is current only while the data vintage at its cutoff is unchanged (strategy-lab spec, Definitions, "Vintage"). A repair that writes a row known on or before a trial's cutoff makes that trial stale. The next plain `sweep run` reruns every stale variant, and **every rerun counts in N** (it raises the bar every later promotion must clear). So keep releases few and large: one batch, not one name a night.
- **Old results must stay traceable.** A trial is only checkable against the store it read. The backup taken before each release is that store. The record says which backup holds which state.

## The rule

1. **Every row-changing repair on the owner's store is one named release.** This covers `repair-resolution` (a real run), `master-retract`, `repair-bars` (T140c) and any hand fix that inserts, updates or deletes rows. The nightly `ingest` is not a release.
2. **Before it:** run `uv run tradepartner store backup`, then `decision data-release open` with its printed copy path.
3. **After it:** `decision data-release coverage --name <name> --record`, then `decision data-release close`, with the sessions the repair touched. Close refuses a bar, action or master-row release without a passing coverage record.
4. **One batch per release.** Do every fix the release is for, in one sitting, then close it. Do not open a second release while one is open.
5. **Paper windows are off limits.** Once T71 starts, no release touches a session inside an open paper window. The daily ingest is the only writer there (#1303 accepted policy; [ADR 0016](../decisions/0016-development-boundary-and-forward-exams.md), point 7). A forward exam compares the paper book with a backtest recomputed from the store, so a repair there would move the exam with no change in the book.
   **One exception (2026-10-11, #1497, owner-approved; [ADR 0016](../decisions/0016-development-boundary-and-forward-exams.md) point 7 carries the note).** A filing stamp inside the window may be corrected **earlier**, to the time its SGML header gives, by at most New York's offset (a stamp the SEC's API served late), when a read-only pre-check shows that no paper decision read the row. The pre-check is `scripts/restamp_precheck.py` (data-foundation plan, amendment 2026-10-11, decision (d), which defines it): the open windows, every instant a paper run of any kind read the store at (each window's `started_at`, `close(S-1)` and `close(S)` of each run, the plans' `data_cutoff`, the reports' `close(through_session)`, a standalone reconciliation's `close(S-1)`), and the rows the release could move; it passes when there is no such instant, or when no candidate row has `known_at` within 5 h after one. The reach check also covers rows dated before the window's first session (#1524): a run on the first session reads at `close(S-1)`, and a window started on a non-session day has a `started_at` before it. Keep its output, `precheck.<release>.json`, in the release's folder and its hash in the `before` record. The repair tools (`scripts/repair_stamps.py --window-earlier-ok`, `ingest --restamp-window-earlier-ok`) take that file, refuse without a pass, and check every in-window change against its instants before writing. Run the pre-check, the cache repair and the store restamp in one sitting with the paper jobs stopped (step 2): every paper run adds a read instant, and the restamp refuses a file whose instants no longer match the store. The `after` record lists the in-window changes applied, and its `sessions_to` then reaches into the window. A change that moves a stamp later, a bulk shift, an earlier move larger than the offset, or anything that touches prices, bars or actions in the window is still refused. The exam cannot move, because no decision read the row before the correction and none reads it differently after.
   **A second exception (#2092, data-foundation spec amendment 2026-10-20, open question 47; effective once the owner merges it).** `tradepartner action-retract` may write one `corporate_actions` revision inside an open window: the owner's cancel of an action the source withdrew (or its `--reinstate`), stamped at the clock and never back-dated. It changes no read at any instant before it, so no paper decision or exam moves; it is not a release. Run it only on a halt it explains, outside an ingest run.
   `paper start` refuses (`release_open`) while a release is open, and a gap sign-off must come from a trial run on the released store (#3178).
6. **Run it outside ingest windows and outside a running sweep.** A sweep running through a release fails its open variants with `store changed during run`.
7. **Keep every backup listed.** Each `before` and `record` entry names its backup file. If a data licence ever needs its data deleted (the deletion clause T145 will set), the list of backups is the list of files to walk. Do not delete a backup without noting it in the record (a `reason` on a new `record` entry is enough).

## The record

The store holds the record. The commands, all in the `decision data-release` group:

- `open --name N --backup <path> --reason "..."` writes the `before` row. It opens the backup read-only and refuses unless the backup holds the store's latest `ingested_at`. Only one release can be open, and a name is used once.
- `close --name N --from <session> --to <session> [--reason "..."]` writes the `after` row for the open release. Its time enters `data_vintage`, so trials that read the touched sessions go stale even when the repair only deleted rows.
- `record --name N --backup <path> --trial <id> --reason "..."` writes a closed `record` row: which backup holds the state a trial read. It prints whether the backup's vintage at the trial's cutoff equals the trial's.
- `import-file data/releases.toml` imports the legacy hand-written file once. Imported `after` rows move no vintage.

The real runs of `repair-resolution`, `repair-bars`, `repair-dividends`, `delete-master-rows` and `master-retract --apply` take `--release <name>` and refuse unless that release is open. The commands compute the numbers in the field table below, so you no longer copy them by hand.

### Multi-owner Form 4 role repair (#2720)

Use this sequence to correct stored multi-owner roles (the Form 4 study that first needed it is retired, #2734). The recheck reads the store without writing and caches fetched XML under `edgar.cache_dir/form4_multi_owner/`. Each accession normally needs an index and XML request. The printed 2N estimate is a floor; retries consume additional requests. At 46,358 stored multi-owner accessions, the base estimate is 92,716 requests (about 92.7k), above the default `events.sec_forms_max_requests` cap of 40,000. Run separate quarter ranges, each with its own output file, leaving headroom for retries. Check the count for each range before fetching; a range needing 40,000 or more base requests must be split further.

1. `uv run tradepartner recheck-form4-multi-owner --count-only` to list every stored quarter. Use the reported counts to choose consecutive ranges under the request cap with retry headroom. One quarter per range is a simple starting point.
2. For each range, run `uv run tradepartner recheck-form4-multi-owner --count-only --from-quarter 2022q4 --to-quarter 2022q4`, then `uv run tradepartner recheck-form4-multi-owner --output form4-multi-owner-2022q4.json --max-requests N --from-quarter 2022q4 --to-quarter 2022q4`. Repeat for the next quarter (for example `2023q1`) through the last reported quarter, changing the range and output name each time. Choose N above the printed floor but no higher than the configured cap.
3. If a range stops or its summary lists `retry` accessions, repeat its command with `--resume form4-multi-owner-2022q4.json`. Completed accessions are not fetched again; transient failures are. Do not apply a manifest while `retry` accessions remain.
4. Review each manifest SHA-256 and matching `.summary.json`. Each manifest contains only `roles_differ` rows. Investigate `other_difference` and `unreadable` accessions separately; this repair does not alter them.
5. Back up the store, then open one named release: `uv run tradepartner store backup`; `uv run tradepartner decision data-release open --name NAME --backup PATH --reason "#2720 XML-confirmed Form 4 roles"`.
6. For **each** reviewed range manifest, run `uv run tradepartner repair-form4-multi-owner --manifest form4-multi-owner-2022q4.json --release NAME --expect-rows N --dry-run`, then repeat without `--dry-run` using that manifest's reviewed changed-row count. A rerun with `--expect-rows 0` must report zero.
7. Close the release with `uv run tradepartner decision data-release close --name NAME --from SESSION --to SESSION`, using the touched transaction sessions.

### Stamps still early after `restamp-1382a2` (#2936)

`restamp-1382a2` repaired phase A only: the 2,057 CIKs that backed the universe on 2026-10-11. The stamps of every other CIK stayed as the bulk zip wrote them (an Eastern wall clock labelled UTC, #1382), and every later rebuild re-read them. On the 2026-11-02 store copy, CIKs with a bar in 2026 are early on under 1% of sampled filings and CIKs without one on about 62%, so the leftover is mostly the delisted and dead names. It reaches `facts`, `statement_facts`, `delistings` and `listings` (filing provenance), and about half of the early filings were accepted after 16:00 ET, which makes them visible at that day's close: a one-session look-ahead. Run phase B as its own named release, with the paper jobs stopped:

1. `uv run python scripts/repair_stamps.py audit-store --store PATH --sample 300 --apply` on a copy: the before sweep. It exits 1 while any sampled stamp is early or a header could not be read; keep the JSON. It samples `facts` and `statement_facts` only (`delistings` and `listings` carry no accession; they move with the manifest, so they are closed by step 3's unrepaired list, not by the sweep), and a sample bounds the early rate rather than proving none.
2. `uv run python scripts/repair_stamps.py store-ciks --store PATH --out store-ciks.csv` (read-only), then `uv run python scripts/repair_stamps.py run --phase rest --universe-ciks <phase A CIK list> --bulk-written <the frozen export> --classes <classes CSV, or an empty one with a `cik,class` header> --store-ciks store-ciks.csv --window-start <first session of the open window> --release restamp-1382b` is the dry run: read `requests_floor` and `requests_ceiling`. Expect an `--apply` above the 10k default `--max-requests`; raise it as an owner decision and see the run's other stops.
3. `--apply` with the same flags, then `ingest --source edgar --restamp-from <manifest> --rebuild-statement-facts`, as in `restamp-1382a2`. Then run `restamp-unrepaired` (or `shift-unrepaired`) over the release's `<manifest>.unrepaired.csv.gz` and the store restamp again. The release is not closed while `<manifest>.unrepaired_ciks.txt` lists a CIK that backs a stored `delistings` or `listings` row.
4. The after sweep: step 1 again, which must exit 0, with the unrepaired list handled as in step 3 (a larger `--sample` for a tighter bound).

### Bulk Form 4 title repair (#2708)

The bulk parser reads title values from `NONDERIV_TRANS` only. It does not read `DERIV_TRANS`, `NONDERIV_HOLDING`, or `DERIV_HOLDING`. For the old CSV-wrapped title values, build and review a deterministic manifest from the cached quarter zips and the read-only store:

```bash
uv run tradepartner build-form4-titles-manifest --zip-dir data/edgar_cache/insider --output /tmp/form4-titles.json
uv run tradepartner repair-form4-titles --manifest /tmp/form4-titles.json --release <open-release> --expect-rows <manifest-count> --dry-run
uv run tradepartner repair-form4-titles --manifest /tmp/form4-titles.json --release <open-release> --expect-rows <dry-run-count>
```

Keep the printed manifest SHA-256 with the release notes. The builder defaults to the configured EDGAR insider cache directory and refuses unmatched stored bulk rows and title differences beyond the SEC's CSV quoting. The apply step verifies the zip hashes and current row values, changes `security_title` and `ingested_at` on changed rows, and records the manifest hash in `ingestion_runs`. `known_at` stays unchanged. Take the backup and open the named release first; close it with the affected sessions after verification.

The legacy file lives beside the store, in `data/` (gitignored, so it never reaches the public repo). Each entry was one `[[release]]` table, append-only. Its format, still what `import-file` reads (the numbers are illustrative):

```toml
[[release]]
name = "repair-13-tickers"
stage = "before"
made_at = 2026-10-10T14:05:00Z
backup_path = "data/tradepartner.duckdb.bak-20261010-1405"
store_max_ingested_at = 2026-10-09T05:48:12.523886Z
data_vintage = 2026-10-09T05:48:12.523886Z
cutoff = 2026-04-29T20:00:00Z
sessions_from = 2016-01-04
sessions_to = 2026-04-29
reason = "#1314: 13 names hold another company's prices; repair after the T114 sweep"
```

The fields:

| Field | On | Meaning |
|---|---|---|
| `name` | all | The release name. Lowercase, digits and hyphens. A `before` and its `after` share one name; record the stamped backup path separately. |
| `stage` | all | `before` (written before the repair), `after` (written after it) or `record` (a closed note about a state that already exists, such as the back-fill below). |
| `made_at` | all | When you wrote the entry. UTC, with the `Z`. |
| `backup_path` | `before`, `record` | The backup file, as a path from the project root. Leave it out on `after` (the `before` names it). |
| `store_max_ingested_at` | all | The store's latest `ingested_at` at that moment (the command below prints it). |
| `data_vintage` | all | The data vintage at `cutoff`: the latest `ingested_at` over fact rows with `known_at` on or before `cutoff`. |
| `cutoff` | all | The UTC time the vintage is computed at. For `before` and `after`: the close of `sessions_to`, read from the trading calendar (`tradepartner.calendar.session_close`), never assumed: it moves with daylight saving time and half days. For `record`: the trial's `data_cutoff`. |
| `sessions_from`, `sessions_to` | all | On `before`: the sessions you plan to touch. On `after`: the sessions the repair actually touched. On `record`: the trial's window. |
| `trial` | `record` | The trial id whose state the backup holds. |
| `reason` | all | One line: why, and the issue number. On `after`, say anything that differs from the plan. |

**A retract-only repair** (bars moved to `retracted_rows`, nothing written; `repair-resolution`, `repair-bars`, `repair-dividends`, `repair-spinoff-splits` and `delete-master-rows` retract rather than delete since T390 and T392, ADR 0029) changes no `ingested_at` the vintage can see, so on its own it would not stale the trials that read those sessions. The `after` row `decision data-release close` writes fixes that: its time enters `data_vintage` for every cutoff on or after its `sessions_from` (`store/registry.py`). Imported legacy `after` rows move no vintage, so for a release recorded only in the TOML file, and as a belt-and-braces step after any release that deletes or retracts rows, do this: for each sweep whose trials read the touched sessions, run `sweep run <slug>` (it reruns any variant that went stale), then, once the sweep reads complete, `sweep run <slug> --rerun`, so no trial on the old rows can still select. Each rerun counts in N. Say in the `after` entry's `reason` that the release deleted or retracted rows and which sweeps you reran.

## Read the two numbers

This opens the store read-only, so it is safe whenever no writer holds the store. Pass the store path and the cutoff:

```bash
cd ~/Projects/tradepartner
uv run python -c "
import sys, duckdb
from datetime import datetime
from tradepartner.store.registry import data_vintage, store_max_ingested_at
conn = duckdb.connect(sys.argv[1], read_only=True)
conn.execute(\"SET TimeZone='UTC'\")
cutoff = datetime.fromisoformat(sys.argv[2])
print('store_max_ingested_at =', store_max_ingested_at(conn).isoformat())
print('data_vintage =', data_vintage(conn, cutoff).isoformat())
" data/tradepartner.duckdb 2026-04-29T20:00:00+00:00
```

Write the printed times into the entry with a `Z` in place of `+00:00`.

## Step by step: one release

1. **Pick a name and the sessions.** The name says what the batch is (`repair-13-tickers`). List the securities and sessions the repair will touch.
2. **Check the gates.** No paper window covers those sessions (once T71 starts). No ingest or `paper run` is running and none is due. No sweep is running. Stop the scheduled jobs as in [scheduling.md](scheduling.md), "Before pulling a schema migration".
3. **Back up the store.** With nothing running, check free disk first (`df -h`): the store is over 1 GB. Then:
   ```bash
   uv run tradepartner store backup
   ```
   Record the printed copy, log copy (if present) and manifest paths. Open any backup only read-only: opening it for writing may checkpoint its WAL and change the backup. The command refuses an existing target or a busy store and verifies each copy byte for byte. If the UTC minute's name already exists, wait for the next minute and rerun. Never overwrite an existing backup: it may be the only copy of a state a trial read.
4. **Open the release.** `uv run tradepartner decision data-release open --name <name> --backup <printed copy path> --reason "<why, issue number>"`. The command computes and stores the two numbers itself; "Read the two numbers" below is only for checking them by hand.
5. **Run the repair.** Every command in the batch, back to back. Dry runs first where the command has one.
6. **Check it.** `uv run tradepartner health --check --data-only` exits 0, and the checks the release's issue names pass.
   Then `uv run tradepartner decision data-release coverage --name <name> --record` (#3274, ADR 0029, T393). The check reads the store and the release's backup and writes nothing; `--record` then writes its verdict as a `coverage` row of the open release. It lists every security that lost more than `store.release_max_lost_sessions` sessions and whether another id holds an equal bar for each lost session (compared as sets of days); it prints each row the release retracted with its reason and rule, and for bars the sessions no other id holds an equal bar for; and it lists any bar or dividend whose id has no `securities` row (`OWNERLESS`), which fails whatever the threshold. Exit 1 means an unmoved loss, an unreceived retraction or an ownerless row: stop, do not close, and report it. Run it again after each further repair step; the record is stale once the store changes, and `close` refuses a stale or failed record.
7. **Close the release.** `uv run tradepartner decision data-release close --name <name> --from <first session touched> --to <last session touched>`; add `--reason` for anything that differs from the plan. `close` refuses a release that changed bars, actions or master rows (by the row counts `open` recorded, or any row of the release in `retracted_rows`) unless its backup file exists and its newest coverage record passed on the store as it is now. A count-only release (none of those changed) closes with no backup and no record. A release opened before T393 has no recorded counts and always needs the record.
8. **Restart the jobs** (scheduling.md). The next plain `sweep run` reruns any stale variants; each rerun counts in N. If the release deleted or retracted rows, also rerun the sweeps that read those sessions as "The record" above says.

If the repair fails partway, keep the jobs stopped and nothing holding the store. First save the failed live state as evidence with `uv run tradepartner store backup` and record its printed copy, WAL and manifest paths on the release PR/issue. Then restore the pre-release backup:

```bash
BACKUP_COPY="<printed-copy-path>"
BACKUP_WAL_COPY="<printed-log-copy-path-or-empty-string>"
rm -f data/tradepartner.duckdb.wal   # else DuckDB replays the failed repair onto the restored file
cp "$BACKUP_COPY" data/tradepartner.duckdb
if [ -n "$BACKUP_WAL_COPY" ]; then cp "$BACKUP_WAL_COPY" data/tradepartner.duckdb.wal; fi
```

Use the printed WAL path even for an older backup named `<store>.wal.bak-YYYYMMDD-HHMM`. Before opening the restored store, compare the backup manifest's `wal_bytes` with the restored WAL's size (`stat -f %z data/tradepartner.duckdb.wal` on macOS). A numeric `wal_bytes` requires a WAL of that size; `null` requires no restored WAL. Stop on a mismatch.

A legacy release copy with no manifest — the hand-made `data/tradepartner.<name>.duckdb` files, such as the back-fill's `tradepartner.pre-sweep-20261008.duckdb` below — has no `wal_bytes` to compare, so skip that check: confirm no `<copy>.wal` sits beside it, open the copy once read-only to confirm it opens, then restore the copy alone with the block above, with no WAL restored.

Keep the backup itself and the failed-state copy. **A restore from a copy taken before `decision data-release open` removes that release's `before` row**, as well as all later rows; `decision data-release close` then refuses because no release is open. Record the rollback and the removed release ids on the release PR/issue. A retry is a new release with a new name. If the owner instead chooses to open and close a new release solely to record the rollback in the store, its `after` row enters `data_vintage` and stales affected trials; decide that explicitly before writing it. A full unwind also restores the paper-window state captured by the chosen backup, so verify that state before restarting any paper job.

## The back-fill: the state H1's holdout trial read

H1's holdout trial (trial 4, `h1-momentum-12-1`, kind `holdout`) ran on 2026-10-08, before any release was recorded. The record gets one closed `record` entry for it, so the store state it read is named before the first repair (T141) changes the store.

The backup is `data/tradepartner.pre-sweep-20261008.duckdb`, the newest backup taken before T141. It was checked read-only:

- Trial 4's row in that backup: window 2023-12-29 to 2026-09-30, `data_cutoff` 2026-09-30T20:00:00Z, `data_vintage` 2026-10-08T02:48:17.200099Z, `store_max_ingested_at` 2026-10-08T05:48:12.523886Z, started 06:01:22Z, finished `ok` at 06:46:34Z.
- `data_vintage` computed on that backup at the same cutoff: 2026-10-08T02:48:17.200099Z. **Equal.** The backup's `store_max_ingested_at` is also equal to the one on trial 4's row, so no ingest ran between the trial and the backup. The backup is the state trial 4 read.
- The two older backups (`pre-ingest-20261008`, `pre-reingest-20261007`) predate trial 4 and do not contain it.

The entry (its `made_at` is when it is written):

```toml
[[release]]
name = "pre-sweep-20261008"
stage = "record"
made_at = 2026-10-08T21:50:00Z
backup_path = "data/tradepartner.pre-sweep-20261008.duckdb"
store_max_ingested_at = 2026-10-08T05:48:12.523886Z
data_vintage = 2026-10-08T02:48:17.200099Z
cutoff = 2026-09-30T20:00:00Z
sessions_from = 2023-12-29
sessions_to = 2026-09-30
trial = 4
reason = "Back-fill (#1303 item 1): the state H1's holdout trial 4 read. data_vintage at trial 4's cutoff on this backup equals trial 4's stored data_vintage, and store_max_ingested_at equals trial 4's, so the backup is that state; no ingest between."
```

Keep this backup until H1's holdout result no longer needs checking. It is the only copy of the state the holdout was spent on.
