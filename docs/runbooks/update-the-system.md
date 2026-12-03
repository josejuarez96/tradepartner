# Runbook: update the system, and back up or restore the store

**For:** Jose, running this yourself  ·  **Date:** 2026-10-29  ·  **Issue:** [#1938](https://github.com/josejuarez96/tradepartner/issues/1938), [#2565](https://github.com/josejuarez96/tradepartner/issues/2565)  ·  **Checked against:** the CLI migration gate and `src/tradepartner/store/schema.py`

Two jobs on this page. Part 1 is the routine for pulling new code. Part 2 is what to do when the store file itself is damaged (disk fault, power loss, a bad copy). Both run from the main checkout, in Terminal, as you:

```bash
cd ~/Projects/tradepartner
```

Why a copy matters: a schema upgrade cannot be undone in place. Keep the owner's copy from step 4 for rollback. After the pull, `ingest` or a paper write command automatically takes a verified `pre_migration` copy before upgrading an older store. The automatic retention sweep keeps the newest two marked copies by default (`STORE__PRE_MIGRATION_BACKUPS_TO_KEEP`, minimum one); it leaves owner-made and release copies alone. The detail is in [scheduling](scheduling.md), "Before pulling a schema migration".

## Part 1: update the system

**When.** Pick a quiet time: between 10:30 and 16:00 ET on any day. Never between 16:00 and 21:00 ET (the ingest runs at 18:30, every day) and never between 08:00 and 10:00 ET (the paper run at 08:05 can place orders). Times are ET; if your Mac is on another time zone, convert as [scheduling](scheduling.md) says.

**1. Make sure the checkout is clean and nothing is using the store.**

```bash
git status --short          # prints nothing when the checkout is clean
git branch --show-current   # prints: main
STORE_PATH=$(uv run python -c "from tradepartner.config import get_settings; print(get_settings().store.path)")
lsof "$STORE_PATH" || echo "nothing has the store open"
```

Do not `export STORE_PATH`: the settings loader refuses an environment name that misspells a setting such as `STORE__PATH` (#3589); only the dead `ALPACA_PAPER` name, or a name with an unknown first part, warns on stderr and is ignored (#3790).

If `git status` lists files or the branch is not `main`, stop and ask Claude. If `lsof` lists a process (a `sweep run`, a backfill, the dashboard, a job), wait for it to finish or close it, then run the last line again.

**2. See what is coming, and whether the store layout changes.**

```bash
git fetch origin
git log --oneline HEAD..origin/main                 # the changes you are about to pull
git diff HEAD origin/main -- src/tradepartner/store/schema.py | grep '^[-+]CURRENT_SCHEMA_VERSION ='
```

- **The last command prints nothing:** the store layout is unchanged. You may skip steps 3 and 4 and go to step 5. A copy is still cheap if you want one.
- **It prints two lines** (one starting `-`, one starting `+`): the new code requires a schema upgrade. Do steps 3 and 4, then run `ingest` in step 5.

**3. Stop every job, and confirm they are idle.**

```bash
launchctl list | grep com.tradepartner
```

Each line is `PID  exit-code  label`. The first column must be `-` (idle) on every line. A number there means that job is running: wait a few minutes and run the line again. The labels it lists are the jobs that are loaded now (the ingest job, the paper job, and any per-book or `collect` job). Save that list, then unload exactly those jobs:

```bash
[ -s "$STORE_PATH.jobs" ] && echo "stop: $STORE_PATH.jobs already lists jobs from an earlier run; read it, then delete it" || launchctl list | awk '/com\.tradepartner/ {print $3}' > "$STORE_PATH.jobs"
cat "$STORE_PATH.jobs"
for L in $(cat "$STORE_PATH.jobs"); do launchctl bootout gui/$(id -u)/$L; done
launchctl list | grep com.tradepartner || echo "all jobs unloaded"
```

Unloaded jobs do not run. Your plist files are untouched.

**4. Copy the store.** Check there is room first: the store is over 1 GB.

```bash
df -h .
uv run tradepartner store backup
```

The command refuses if anything has the store open (go back to step 3), refuses if a copy with the same minute already exists, and never deletes or overwrites anything. It copies the store to `$STORE_PATH.bak-YYYYMMDD-HHMM` (the time is UTC, not your local time), and its `.wal` file (if there is one) to `$STORE_PATH.bak-YYYYMMDD-HHMM.wal`. It checks each copy byte for byte and writes `$STORE_PATH.bak-YYYYMMDD-HHMM.manifest.json` beside them with the code commit, the schema version and the file sizes. `copy matches the store byte for byte` must print. Write down the printed paths. The manifest records the code you were on, which a restore needs. This copy is a plain safety copy. A copy made for a data release follows the additional [data-releases](data-releases.md) rules. Never overwrite or delete a release copy. The command runs only when you start it; there is no schedule.

**5. Pull and sync.**

```bash
git pull --ff-only
uv sync
```

`--ff-only` refuses if the checkout is not a simple fast-forward. If it refuses, stop and ask Claude.

**Run `ingest` first after pulling**, while the jobs are still unloaded. It checks the store version, makes the automatic pre-migration copy when needed, and upgrades the schema before the paper job can run. Use the normal `uv run tradepartner ingest` command; `--dry-run` refuses an older store and does not migrate it. If a manual copy was made in the same UTC minute, wait until the next minute before running it. If the copy or disk-space check refuses, leave the jobs unloaded and resolve the reason before retrying.

**6. Load the jobs again.**

```bash
for L in $(cat "$STORE_PATH.jobs"); do launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/$L.plist; done
launchctl list | grep com.tradepartner
```

Only the jobs saved in step 3 come back, so a plist you had parked on disk stays off. Every label in `$STORE_PATH.jobs` must be listed again. (In a new Terminal window, run step 1's `STORE_PATH=` line first.) A job you had already switched off on purpose before the update (`launchctl disable`) will refuse to load; that is fine, leave it off. The jobs run whatever code is checked out, so the next scheduled run uses the new code. Do not run `kickstart` to test it ([scheduling](scheduling.md), "Install, test, remove").

**7. Check it.**

```bash
uv run tradepartner paper status --all
uv run tradepartner health --check
```

Every book should say `last run ok` and `kill switch released`, and `health --check` should exit 0 (`echo $?` prints 0).

These two commands only read. If they refuse an older store, keep the jobs unloaded and run `ingest` as in step 5. Do not run `paper run` or `kickstart` to force a migration.

### Store newer than the code: what refuses, and the way back

A store with a schema version newer than this checkout is refused by `ingest`, paper write commands, and read-only paper reports, checks, shakedown, status and lots reconciliation. `--dry-run` cannot change that version. Pull the matching newer code and run `uv sync` before using the store. If you must return to the older code, stop all jobs and restore the verified `pre_migration` copy made before the upgrade, following Part 2's WAL and manifest checks. Restoring that copy loses writes made since it was taken; review the resulting data and paper gap before loading jobs again.

**8. Look at the first runs.** After the next 18:30 ingest and the next 08:05 paper run, check both exit codes:

```bash
launchctl print gui/$(id -u)/com.tradepartner.ingest | grep "last exit code"
launchctl print gui/$(id -u)/com.tradepartner.paper | grep "last exit code"
```

(For a per-book job, use its own label from `$STORE_PATH.jobs`.) Both should say 0 (what other codes mean: [scheduling](scheduling.md), "What a `paper run` exit code means"). When you have finished, also delete `$STORE_PATH.jobs`. Delete the step 4 copy and either WAL name only after both runs finished `ok`, with the exact stamp (no wildcard, and never a release copy):

```bash
rm "$STORE_PATH.bak-YYYYMMDD-HHMM" "$STORE_PATH.bak-YYYYMMDD-HHMM.manifest.json"
[ -f "$STORE_PATH.bak-YYYYMMDD-HHMM.wal" ] && rm "$STORE_PATH.bak-YYYYMMDD-HHMM.wal"
[ -f "$STORE_PATH.wal.bak-YYYYMMDD-HHMM" ] && rm "$STORE_PATH.wal.bak-YYYYMMDD-HHMM"
```

(Run step 1's `STORE_PATH=` line first in a new Terminal window.)

**If the new version breaks something**, restore using Part 2, steps 1 to 5 in order (stop, keep what is there, pick the copy, restore, check). Do not skip step 2: it moves the migrated store and its log aside. Do not use `git revert` or `git reset` on `main`.

## Part 2: a store damaged outside a release

Use this when the store file is damaged by something else: a disk fault, a power cut mid-write, a failed copy, a Mac that crashed during a run. Signs: any command fails with a DuckDB error about the file, a checksum, or the write-ahead log (the `.wal` file); `health --check` cannot open the store; or the file is missing or empty.

Do not start by restoring. The damaged file may still be the best record you have.

**1. Stop writing.** In the same Terminal window, set `STORE_PATH` (the `STORE_PATH=` line from Part 1, step 1), then do Part 1, step 3 (list, confirm idle, unload every job). Close the dashboard and any other session that uses the store.

**2. Keep what is there.** Move the damaged files aside; do not delete them.

```bash
STORE_PATH=$(uv run python -c "from tradepartner.config import get_settings; print(get_settings().store.path)")
DAMAGED=$STORE_PATH.damaged-$(date +%Y%m%d-%H%M%S)
mkdir "$DAMAGED" || echo "stop: that folder exists"
[ -e "$STORE_PATH" ] && mv -n "$STORE_PATH" "$DAMAGED"/
[ -e "$STORE_PATH.wal" ] && mv -n "$STORE_PATH.wal" "$DAMAGED"/
ls -l "$DAMAGED"
```

Never reuse a `damaged-` folder: it may hold the only record of what was lost.

**3. Find the newest good copy.** Look beside the store:

```bash
ls -lt "$(dirname "$STORE_PATH")"
```

Candidates, newest first: a `.bak-YYYYMMDD-HHMM` copy from Part 1, a copy retained for a data release ([data-releases](data-releases.md)), or a Time Machine copy. A `.bak-YYYYMMDD-HHMM` copy has a `.manifest.json` file naming the code it belongs to. If there is no copy at all, stop. Ask Claude before doing anything else. The damaged files you moved aside are the only data left.

**4. Restore from your own copy.** The log file is the one trap. If a `.wal` from the damaged store stays next to the restored file, DuckDB replays it onto the copy. Copies made before the release-backup change keep their WAL at `$STORE_PATH.wal.bak-YYYYMMDD-HHMM`; newer ones use `$BAK.wal`. This block refuses to run until step 2 has moved both damaged files away. Replace `YYYYMMDD-HHMM` with the copy's date and time, and run it in the same Terminal window as step 2:

```bash
STORE_PATH=$(uv run python -c "from tradepartner.config import get_settings; print(get_settings().store.path)")
BAK="$STORE_PATH.bak-YYYYMMDD-HHMM"
if [ -e "$STORE_PATH" ] || [ -e "$STORE_PATH.wal" ]; then echo "stop: do step 2 first"; else
  cp "$BAK" "$STORE_PATH"
  if [ -f "$BAK.wal" ]; then
    cp "$BAK.wal" "$STORE_PATH.wal"
  elif [ -f "$STORE_PATH.wal.bak-YYYYMMDD-HHMM" ]; then
    cp "$STORE_PATH.wal.bak-YYYYMMDD-HHMM" "$STORE_PATH.wal"
  fi
  cat "$BAK.manifest.json"
fi
```

Before opening the restored store, compare the manifest's `wal_bytes` with the restored `$STORE_PATH.wal` file size (`stat -f %z "$STORE_PATH.wal"` on macOS). If `wal_bytes` is a number, the WAL must exist and match that size; if it is `null`, no WAL should have been restored. Stop if either check fails. The manifest also holds the commit (`git_commit`) the copy was taken under. If it differs from the commit you are on now (`git rev-parse HEAD`), and your update crossed a store-version change, check out that commit before any job loads, because an `ingest` or paper write can upgrade the store again:

```bash
git checkout "$(uv run python -c 'import json,sys; print(json.load(open(sys.argv[1]))["git_commit"])' "$BAK.manifest.json")"
uv sync
```

When you decide to move forward again, run `git checkout main`, then `uv sync`, then Part 1 from step 2. A copy that was made for a data release is restored by that release's own rule ([data-releases](data-releases.md), the rollback block).

**5. Check the restored store before the jobs run.**

```bash
uv run tradepartner health --check
uv run tradepartner paper status --all
```

These only read. If they fail, put the files back from `$DAMAGED` and ask Claude.

**6. Expect a gap, and close it deliberately.**

- **Market data.** Bars and filings after the copy are missing. `health --check` lists missing sessions. Refill them with `uv run tradepartner ingest --backfill --since YYYY-MM-DD` (the date after the copy), with the jobs still unloaded. If the gap is more than a few sessions, ask Claude first: a refill stamps new `known_at` times, which can matter to trials already run.
- **Paper books.** If a book traded between the copy and the damage, Alpaca has orders the journal does not. The next paper run raises a `reconciliation` alert and halts that book, by design. Do not resume blind. Ask Claude to read the gap first ([scheduling](scheduling.md), "Kill switch").
- **Trials.** A trial run after the copy is gone from the registry. Do not re-run to "make it look the same": a re-run counts again in N. Tell Claude which trials are missing.

**7. Load the jobs again** (Part 1, step 6) only after steps 5 and 6 look right.

## NOT VERIFIED

- How DuckDB behaves on every kind of damaged file. The steps above assume only that a clean copy exists, not that a damaged file can be repaired.
- Whether a Time Machine copy of a store that was open while it was copied is consistent. Prefer your own `.bak-YYYYMMDD-HHMM` copy, which you took with the jobs stopped.
- A backup schedule does not exist; the copy runs only when you start `store backup`. Copies of a store made while it was open are refused, not repaired.
