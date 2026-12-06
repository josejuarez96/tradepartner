"""The `tradepartner` command (Phase 2 plan T19; spec reqs 9, 11, 12 and "CLI";
Phase 3 plan T42, backtest spec reqs 10-12 and 16).

- `tradepartner ingest [--source alpaca|edgar|all] [--backfill --since DATE]
  [--dry-run]` runs `ingest.ingest_session`, or `backfill.backfill` with
  `--backfill`, over the real sources built from settings: `EdgarFilingSource`
  and an `AlpacaPriceSource` whose ticker resolver is read from the store when
  the price side first fetches (`StorePriceSource`), so it sees the listings the
  EDGAR chunk has just committed. It prints one line per source and exits with
  the result's code: 0 when every source is `ok`, 1 otherwise.
  `--backfill --since DATE --source alpaca --fill-holes [--dry-run]` runs
  `backfill.fill_holes` instead (#831): the dry run lists the (security,
  month) holes in the backfill's committed months, needs no Alpaca secret
  and fetches nothing; the real run refetches them and exits 0 only when
  every month it fetched is `filled`. Only holes the store's resolver can
  assign are listed or fetched; the rest are counted per reason (#876). A
  rename lead's gap inside a month with stored bars is a hole too (#891).
  `--security ID` (repeatable, or comma-separated) limits both to the named
  securities; a named id with no hole fetched is listed with why, not an
  error. `--bulk-from-cache` (#660) builds the EDGAR source with
  `reuse_cached`: company facts come from the cached `companyfacts.zip`
  with no request for it. `--rebuild-statement-facts` deletes and
  re-ingests `statement_facts` in the EDGAR chunk's transaction and needs
  `edgar.statement_facts_enabled`. `--rebuild-classifications` (#1541,
  T182) deletes the covered securities' `classifications` rows and writes
  the build's at their own `known_at` in the same transaction. All are off
  by default and refused with `--backfill` or `--source alpaca` (usage error, 2). `--restamp-from
  MANIFEST` (#1382, T166b) moves the stored stamps a stamps-repair manifest
  repairs (`ingest.restamp_from_manifest`) in the EDGAR chunk, then writes
  the day's filings as usual; it needs `--source edgar` and no `--backfill`,
  prints the moved rows per table and each refused CIK, and a change inside
  an open paper window fails the run with nothing written.
  `--restamp-window-earlier-ok PRECHECK` (#1497, T166e) takes the
  pre-check file `scripts/restamp_precheck.py` wrote for the manifest's
  release (from its name, `v<PARSER_VERSION>.<release>.manifest.csv`):
  with it a late stamp inside the window moves earlier to its SGML time
  when the file passes and still matches the store
  (`ingest.restamp_from_manifest`); any other in-window change still fails
  the run with nothing written.
  `--source edgar --sec-forms-only` (#2624) runs `ingest.ingest_sec_forms`:
  the EDGAR backfill's SEC ownership forms step alone, from
  `events.sec_forms_backfill_start`, for the stored securities' CIKs, with no
  full filing index or master build; it takes no other flag.
  `--source edgar --sec-forms-since DATE` (#4096) runs
  `ingest.ingest_sec_forms_current`: the nightly's current SEC forms step
  (13D and Form 4 filed in the window) one committed New York day at a time
  from DATE to today, yielding the store to the nightly's quiet interval; it
  never reads the history and takes no other flag. Every SEC-forms path and
  the nightly run under the SIGUSR1 stack dump (#4074).
- `tradepartner backfill-benchmark SYMBOL --since DATE [--cik --name
  --exchange]` runs `backfill.backfill_benchmark` (#840): the owner's one-off
  for a configured benchmark the store lacks (MTUM), seeded from the three
  options when no benchmark security lists the symbol, then fetched month by
  month through the same `StorePriceSource`. It needs the Alpaca keys, prints
  one line per month and exits like `ingest`; a refused symbol or identity is
  a usage error (2), with nothing fetched.
- `tradepartner close-gap --reference FILE [--symbol SPY]` (#3077) compares a benchmark's
  stored daily closes with owner-supplied official closes (`session,close` CSV) and exits 1
  on any session off by more than `index_check.max_close_gap`; read-only.
- `tradepartner identity-check [--history ID]` (#3275, ADR 0029, plan T396) runs the
  identity answer key (`store.identity_answer_key`) against `store.path` through the
  resolver and the listing ends (`health_identity_check`): one line per miss with the
  fact's citation. Exit 0 when every expectation is met, 1 on any miss, 2 when it cannot
  run (no store, unknown history, store busy). Read-only and check only; no option
  names a store path (`tests/test_cli_sweep.py`), so a copy is chosen through settings.
- `tradepartner stale-keys` (#3387) lists every reviewed or config entry whose security id
  is no longer in the store (`dividend_reviews.csv`, `listing_reviews.csv`,
  `spinoff_splits.csv`, `alpaca.accepted_relistings`, `master.keep_successors`), and every
  kept successor superseded by another id on the same listing span; read-only, exits 1 on
  any hit. Superseded hits are read, never acted on: never drop a keep entry without the
  owner.
- `tradepartner index-check [--start YYYY-MM] [--end YYYY-MM] [--out PATH]` runs
  `backtest.index_check_store.run_index_check` (backtest spec
  amendment #1598, plan T245): the whole universe, equal and cap weight, against RSP
  and SPY by year and month, on read-only connections. **Never a trial**: it opens no
  handle and writes nothing to any store (`--out` writes a JSON file of the same
  masked report). Months after the protected edge print gaps only, with `·` for the
  levels and no level key in the JSON. The option set is pinned (no score, filter or
  name list). Exit 0 when printed, 1 when a month fails (`missing_benchmark_bar
  <symbol> <session>`, a `universe_as_of` error) or the store is missing or busy, 2 on
  a refusal before any month is read (`refused_window`, `refused_rank_by`, a SPY or
  RSP identity error).
- `tradepartner health [--check] [--jumps-before DATE]` prints
  `health.health_report` at the current time; `--jumps-before` limits the
  price-jump review list (#787) to sessions before DATE, and the
  shares-outlier review list (#845) to facts dated before it, so the owner
  can review a hypothesis's in-sample entries without reading its holdout
  period.
  `--check` exits 1 when any integrity rule fails and names the rules. It
  also warns, without failing, when the latest EDGAR run row reports
  quarantined accessions (the T11h failure policy): those filings get no
  further request until the owner clears them.
- `tradepartner master-retract [--apply --expect-rows N --expect-digest D
  [--allow-traded]]` runs `retract.master_retract` (#859): the dry run (the
  default) builds the master as an EDGAR ingest would and lists every stored
  `securities` or `listings` filing row the current rules no longer derive,
  with a digest, changing nothing; with `--apply` and the dry run's count and
  digest it retracts them (refused, writing nothing, on another set, or on a
  traded name without `--allow-traded`). Needs the EDGAR user agent.
  `--apply` also needs `--release <name>`, the open data release.
- `tradepartner repair-resolution [--security ID ...] [--dry-run | --expect-bar-rows N
  --expect-action-rows M --release <name>]` runs `repair.repair_resolution`
  (#819), and `tradepartner repair-bars --security <id> --from <session> --to
  <session> --release <name> [--dry-run | --expect-bar-rows N
  --expect-action-rows M]` runs `repair.delete_bars` (#1319, data-foundation
  plan T140c): one security's Alpaca bars and actions on those sessions, every
  revision. Both list the row counts on a dry run; a real run deletes only
  those counts, only inside the open data release named by `--release`
  (`docs/runbooks/data-releases.md`), and exits 1 on a refusal, 2 on a usage
  error. `tradepartner repair-dividends --release <name> [--to <session>]
  [--dry-run | --expect-action-rows N]` runs `repair.retract_dividends`
  (#1613, data-foundation plan T186) under the same rules: it deletes the
  retract identity of every `duplicate` entry of the reviewed list
  (`store/dividend_reviews.csv`) with an ex-date on or before `--to`, counts
  the later ones deferred, retracts and lists (`COMBINED`) every live dividend
  that equals the sum of its key's other dividends (#4099), and lists every
  stale entry (a dry run exits 1 on any; a real run refuses).
  `tradepartner repair-spinoff-splits --release
  <name> [--dry-run | --expect-action-rows N]` runs
  `repair.retract_spinoff_splits` (#3058) under the same rules: it deletes
  every row of each split identity on the reviewed spin-off list
  (`store/spinoff_splits.csv`), and lists every stale entry. `tradepartner
  spinoff-backfill --since <date> [--through <date>] --release <name>
  [--dry-run]` runs `ingest.ingest_spinoff_backfill` (#3058): Alpaca's
  `spin_offs` asked per symbol, month by month, for the months before
  `alpaca.actions_backfill_floor` that the symbol-less scan cannot reach.
- `tradepartner build-form4-roles-manifest --zip-dir DIR --output FILE`
  reads the store and cached insider zips to list rows with the old bulk role
  parse. `repair-form4-roles --manifest FILE --release NAME --expect-rows N
  [--dry-run]` checks every stored key, source row, zip hash and raw role before
  updating the four flags and `ingested_at` inside the open release (#2697).
- `tradepartner recheck-form4-multi-owner --count-only [--from-quarter YYYYqN
  --to-quarter YYYYqN]` estimates the SEC requests. With `--output FILE
  --max-requests N [--resume FILE]`, it rechecks bulk multi-owner Form 4
  accessions against cached SEC XML, writing a manifest and summary.
  `repair-form4-multi-owner --manifest FILE --release NAME --expect-rows N
  [--dry-run]` applies only reviewed role changes in the open release (#2720).
- `tradepartner build-form4-titles-manifest --zip-dir DIR --output FILE`
  compares stored bulk titles with the fixed cached-zip parser. `repair-form4-titles
  --manifest FILE --release NAME --expect-rows N [--dry-run]` changes only
  CSV-quoted titles inside an open release (#2708).
- `tradepartner action-retract --security <id> --action-id <source id>
  --reason <text> [--reinstate] (--dry-run | --expect-known-at <iso>)` runs
  `action_retract.retract_action` (#2092, data-foundation plan T262): it
  withdraws one stored corporate action the source withdrew (or reinstates
  it) as a `cancelled` revision known at the clock, never back-dated. The dry
  run prints the latest revision and the `--expect-known-at` a real run needs;
  a real run refuses (exit 1, nothing written) on any other latest revision.
- `tradepartner delete-master-rows --manifest <csv> --release <name>
  [--dry-run]` runs `repair.delete_master_rows` (#1682 lever B,
  data-foundation plan T191): it deletes the reviewed manifest's never-true
  `listings` and `delistings` rows, each refused unless its accession's SGML
  header (fetched from EDGAR; needs the user agent) names the security's CIK
  and was accepted no later than the row's `known_at`, and every row an open
  paper window read. Refused without a release name; a dry run lists the rows
  found and refused (exit 1 on any refused), a real run deletes only a
  manifest with none refused, inside the open release named.
- `tradepartner repair-rename-listings --release <name> [--dry-run |
  --expect-rows N]` runs `repair.repair_rename_listings` (#3057): it adds the
  new-ticker `snapshot` listing row each stored `symbol_changes` revision
  implies where no cover page started the ticker by the change's session
  (PKI -> RVTY, CHK -> EXE), exactly the rows the EDGAR master derives. The
  dry run lists the rows and the refused changes with reasons; a real run
  writes only that count, inside the open data release named.
- `tradepartner repair-restore --release <name> (--from-release <name> |
  --table <t> --key <field> ...) [--dry-run | --expect-rows N]` runs
  `repair_restore.repair_restore` (ADR 0029, T391): it puts retracted rows back
  with their original `known_at`, in its own open release (not the one that
  retracted them), refusing a held key, an open paper window or a count other
  than the dry run's; it prints the `data-release close` command naming the
  restored sessions.
- `tradepartner dashboard` runs the Streamlit shell (`dashboard/app.py`) bound to
  localhost with usage telemetry off (ADR 0011), and exits with Streamlit's code.
- `tradepartner export OUT_DIR` writes every table in the store to
  `OUT_DIR/<table>.parquet` through a read-only connection, and refuses to
  overwrite a file already there.

Phase 3 (T42):

- `tradepartner backtest <hypothesis> [--start] [--end] [--spend-holdout
  --holdout-reason] [--holdout-repeat] [--override-gap --gap-reason] [--note]`
  runs `backtest.run.run_hypothesis` on `settings.store.path`: there is no
  `--synthetic` flag and no store-path option. It prints the trial id and
  status, the base-cost metrics table, the strategy per cost level, the gap
  maxima, the DSR and the flags, and exits 0 for `ok`, 1 for `failed` and 2 for
  any refusal. `--spend-holdout` without a non-blank `--holdout-reason`, a reason
  without its flag, or a bad date is refused before any trial is opened; an
  unregistered slug likewise. `--override-gap` without `--gap-reason` is left to
  the run, which records it as `refused_gap`.
- `tradepartner hypothesis register <file>` registers the file and prints the
  full frozen set and its hash (spec req 10). With `--operations-book-of
  <variant-slug> --reason` (both or neither; strategy-lab spec req 1, amendment
  2026-10-10, paper plan T160b) it registers an operations file of that sweep
  variant or pre-lab hypothesis (differing only in `execution.fill_price` and a
  higher `costs.per_side_bps`, #3118 item 2) through
  `hypothesis.register_operations_book` and also prints the
  `operations_book` decision's id; it is never a promotion.
- `tradepartner trials [--hypothesis] [--include-synthetic]` lists trials newest
  first, `unfinished`, failed and refused ones with their message; synthetic
  trials only when asked for.
- `tradepartner decision gap-signoff --trial <id> --reason` appends a
  `gap_signoff` owner decision for an `ok` trial, with its gap maxima and the
  frozen threshold (spec req 12, ADR 0003 rule 8).
- `tradepartner decision data-release open --name --backup --reason`, `close
  --name --from <session> --to <session> [--reason]`, `record --name --backup
  --trial <id> --reason` and `import-file <path>` write the named data releases of
  `docs/runbooks/data-releases.md` (#1319, data-foundation plan T140b) through
  `store.registry`'s release writers: `open` the `before` row (the backup, read
  read-only, must hold the store's latest `ingested_at`), `close` the open
  release's `after` row with the sessions touched, `record` a closed row for the
  backup that holds a trial's state (its vintage at the trial's cutoff, whether
  it equals the trial's, and the repair runs since), and `import-file` the
  hand-written `data/releases.toml` once, every entry checked before anything is
  written, then one transaction per release. Exit 0 when written, 1 on a
  refusal or a busy store, 2 on a usage error.
- `tradepartner decision development-boundary --date <YYYY-MM-DD> --reason` writes
  a new `development_boundary` row (ADR 0016 points 1 and 6; data-foundation plan
  T142b) through `registry.write_development_boundary`, which refuses a date on or
  after the `holdout.start` of any registered non-oracle family (spent, unspent or
  forward) or on or before any such family's `in_sample_start`. The boundary moves
  only by a new row. Exit 0 when written, 1 on a refusal or a busy store, 2 on a
  usage error.
- `tradepartner decision shakedown-span --sessions N --order-sessions M --reason`
  writes a `shakedown_span` row (ADR 0017 part E; paper-trading plan T157): the
  span opens at the session after it, and its two thresholds are the row's,
  never settings; a new row restarts the span. `tradepartner decision
  shakedown-note --alert <id> --reason` writes a `shakedown_note` row naming an
  existing alert, refusing an unknown one. Both write through
  `registry.record_decision`. Exit 0 when written, 1 on a refusal or a busy
  store, 2 on a usage error (a blank reason, `--order-sessions` below 1 or above
  `--sessions`).

Research registry (research-registry spec req 11 and req 14; plan T83):

- `tradepartner experiment register <file>` registers an experiment file from
  `research.experiments_dir` and prints its registration id and hashes.
- `tradepartner experiment open <slug> --dataset <id> --split <split> --config
  <json file> [--configurations <n>] [--spend-holdout --holdout-reason]
  [--holdout-repeat] [--note]` opens a run on `settings.store.path` and prints
  its id: exit 0 when it opens, 2 on a gate's refusal, which is recorded as the
  run's result. `--spend-holdout` without a non-blank reason, a reason without
  its flag, `--holdout-repeat` without `--spend-holdout`, `--configurations`
  under 1 and a config that is not a JSON object are refused before anything is
  written, as are an unknown slug or dataset. A registration with a `[study]`
  table takes `--configurations` from its `study.configurations` and refuses a
  different value (amendment 2026-10-28 #2440); any other defaults to 1.
- `tradepartner experiment study --run <id>` runs the event-study runner on an
  unfinished run (`attach_run`, `research.load_dataset`, `run_study`,
  `write_result`) and prints its primary, kill lines and artifact through the
  `cli_record` scrub. A run with a result row, a registration without
  `[study]`, a run under a superseded registration and a handle from another
  store are refused (exit 2) with nothing written; any exception after that
  closes the run `failed` with its scrubbed message (exit 1, as does a
  `failed` result).
- `tradepartner experiment abandon --run <id> --reason` appends the run's
  `abandoned` result.
- `tradepartner experiments [--registration] [--family] [--kind]
  [--include-synthetic]` lists runs newest first with outcome, verdict,
  confirmatory, split, holdout flags and unfinished rows.
- `tradepartner dataset register --name --version --path --event-start
  --event-end [--event-column] [--split-json] [--sealed <split>]...
  [--sealed-period <start> <end>]... [--locked] [--seed] [--note]` hashes the
  export, checks the declared span against the event column and every sealed
  split's rows against the sealed periods, and records the version.

Research labeling (research-labeling spec C12 and req 18, amendment 2026-10-08
#1330; plan T124). Each command calls its own module, `store.db`'s connections
and `store.registry.code_version`, and prints through the `cli_record` scrub:

- `tradepartner corpus fetch departure-reason [--since] [--until] [--cik]...
  [--limit] [--max-requests]` runs `corpus.departure_fetch.fetch_departure_corpus`
  through the paced EDGAR client, prints the requests still to make once the
  listing ends are known (stopping there above `--max-requests`, T168), then the
  corpus path and its count identity.
- `tradepartner research frame build departure-reason --corpus <path> --as-of
  <t> [--register]` runs `research.labeling.frame.build_frame` at `t` (an ISO
  datetime with its UTC offset) and either registers the frame
  (`frame.register`, on an `open_for_write` connection) or prints the `dataset
  register` line that would.
- `tradepartner research gold [--frame <id> --seed <s> [--n 150] --exclude
  <csv> --seeds <csv>] [--lock]` builds the gold session (`gold.build_gold_session`, the
  frame's export read at its content address in the research store and checked
  against the row's SHA-256) or, with no flags, resumes
  it (`gold.open_gold_session`, which refuses flags that differ from the
  session); `--lock` alone locks an existing complete session and launches
  nothing. On a complete session both first print the basis counts (#1492) and
  lock only at or above the floor, `primary.min_clusters` of
  `departure-reason-pilot.md` in `research.experiments_dir` (parsed by the
  experiment parser); under it they print the floor and the suggested `n` for
  an extension and exit 0 unlocked. `--extend <n>` (alone, on a complete
  session) raises the session's overall `n` by the next cases of the same
  seeded `pilot` permutation (`gold.extend_gold_session`), then opens the page
  on them; the floor check runs again at completion.
- `tradepartner research review --run <id> [--finish]` builds or resumes the
  review session of an unfinished batch run (`review.build_review_session`, on
  a read-only connection); `--finish` alone finishes a fully decided session
  and launches nothing.
- Both page commands close every connection they opened, then launch `streamlit
  run` on `REVIEW_PAGE` through the same launcher as `dashboard`, with
  `--server.address localhost --browser.gatherUsageStats false` before `--` and
  `--session <path>` after it (`research review` also passes `--code-version
  <commit>[+dirty]`). The page writes no store. Once the launcher returns (the
  page's own stop, Ctrl-C or any exit status) the command reads the session: a
  complete one is locked (`gold.lock_gold`) or finished (`review.finish`) on an
  `open_for_write` connection and its count and hash are printed (exit 0); a
  partial one prints how many cases or items are open and stays unlocked (exit
  0); a busy store prints "store busy" and exits 1 with nothing written to the
  store. Nothing of a case's content (labels, passages, answers) is printed.
- `tradepartner research label <slug> --dataset <id> --split <split> --model
  <jev-X.Y.Z> [--configurations 1] [--accepted-from] [--accepted-to] [--limit]
  [--drift-gold <id> --drift-baseline-run <id>] [--spend-holdout
  --holdout-reason]` runs one batch (`job.run_batch`) on a non-synthetic run;
  a frame split needs the two drift flags (the drift probe of C5). With
  `--dry-run` it prints `job.dry_run`'s estimate, spend sums and headroom on a
  read-only connection, opens no run and calls nothing. Exit 0 for `ok` or
  `unfinished` (a batch awaiting review), 1 for `failed`, 2 for a refusal.

There is no `research probe`, `research spend` or `research record-fixtures`
command and no `--out` flag (C12). The model client is `make_app`'s
`model_client` edge (`job.CLIENT_FACTORY`, which builds the disabled client
unless both spend ceilings and the key are set in the owner's environment).

Paper trading (Phase 4 spec req 16; plans T67 and T90; ADR 0010 amendment
2026-10-04):

- `tradepartner paper start --hypothesis <slug>`, `stop --reason`, `run`,
  `reconcile`, `kill --reason`, `resume --reason [--accept-broker-fills]
  [--accept-rejections] [--accept-fill-band] [--accept-fill-mismatch]`, `report`,
  `check`, `status`, `abandon --reason`,
  `override --kind [--session --name] --reason` (T67), `settle --order
  <client_order_id> --reason` (T84c; `--order` exactly once) and `true-up --break
  <break_id> --reason` (T283b; `--break` exactly once) each call the one
  `execution` function of that name (`window.start`, `window.stop`,
  `run.tracking_run`, `reconcile_run.reconcile_command`, `window.kill`,
  `resume.resume`, `report.report`, `check.check`, `ops.page_data`,
  `window.abandon`, `window.override`, the page's own writer,
  `window.settle_order`, `true_up.true_up`; `settle` refuses each of req 17's
  gates by its reason code, `true-up` each of #2266 item 9's, and a `ClockError`
  or a broker error is a failure). The broker comes
  from `execution.brokers.build_broker` (a test injects one through `make_app`'s
  `broker`), built with the command's one clock object, which the command also
  hands to the function, so the wrapper `run` builds holds the same clock as the
  adapter (ADR 0007 point 5); a broker that cannot be built is a failure (1),
  its message scrubbed like every other line. A blank `--reason` is a usage error (2) before any
  broker is built. `run` reads `TRADEPARTNER_INVOKED_BY` (`run.invoked_by`).
  No flag selects an endpoint, a run session or a store path, or bypasses the
  switch or a limit: `override --session` names the rebalance session the
  override applies to (spec req 9), never the session a command runs on.
  `--accept-rejections` is spec req 5's owner acceptance of rejection-cap
  verdicts (#472), which lifts no other refusal. `--accept-fill-band` is the
  owner's word that a `fill_price_outside_band` print was checked (#3130): it
  lifts only the prior band refusals and is journaled in `resume_acceptances`.
  `--accept-fill-mismatch` (T400) accepts only the fill ids a `fill_mismatch` halt
  since the last release names, journaled in `resume_acceptances` with the fills.
  `report`, `check` and `status` take `--book <token>` (ADR 0017 B.7, plan
  T156; default `paper.book_id`; a token outside the grammar is a usage error,
  2, before the store is opened): each reads only that book's latest window.
  `status --all` prints `ops.book_summaries`' one line per book instead, and
  is a usage error with `--book`. `--book` selects a book's window, never an
  endpoint or a key pair here (these three commands build no broker).
  **Exit codes.** `paper run` keeps the runbook's table: `RunOutcome.exit_code`
  (0 for `ok`, `no_session` and `skipped_kill_switch`, else 1), 1 for a halt or
  failure, `wrapper.WRITE_FAILED_EXIT_CODE` (3) when the halt path cannot write
  the switch. Every other command exits 0 on success, 1 on a failure (an
  exception, a reconciliation that is not `ok`, a failing `check`; `report` and
  `check` with no window are such a failure), 2 on a usage
  error, 3 when `kill` cannot write its row, and `PAPER_REFUSAL_EXIT`'s code for
  `refused` (the reason code is printed), `locked` and `no_window`.
  **Books** (ADR 0017 B.2 to B.5, plan T155b). `start`, `stop`, `run`,
  `reconcile`, `kill`, `resume`, `abandon`, `override`, `settle` and `true-up` take `--book
  <token>` (default `paper.book_id`; a token outside the grammar is a usage
  error, 2, before the store is opened or any broker built), pass the book to
  their `execution` function and build the broker with `build_broker(settings,
  clock, book)`, that book's own paper key pair. `--book` selects a book, never
  an endpoint: the factory is the paper adapter for every book. `paper run`
  with no `--book` is `run.every_book_run`: every book with an open window, in
  token order, each its own run under its own lock, one line per book (as
  before books when one book runs), a crash in one never stopping the next; it
  exits `WRITE_FAILED_EXIT_CODE` when any book's did, else 1 when any book's
  exit was non-zero, else 0. `paper kill --all --reason` engages every open
  book's switch, one line per book, trying every book even after one fails
  (`no_window` with no open book; it is a usage error with `--book`).
- `tradepartner paper shakedown` (ADR 0017 part E; plan T157b) prints
  `execution.shakedown.shakedown`'s seven lines, E.1 to E.7, over every book,
  each with its finding (the rows, query and thresholds it read only with
  `--verbose`), through
  `store.db.open_read_only` (it writes nothing). The thresholds come from the
  newest `shakedown_span` decision, never `Settings`. It exits 0 only when every
  line passes and 1 otherwise, or when no `shakedown_span` row exists.
- `tradepartner paper lots-reconcile --export <file> --tax-year <y>` parses the
  broker's realised-gains or 1099-B export (`execution.lots_reconcile_export`,
  a stub that refuses every file until the first real export) and compares it,
  through `execution.lots_reconcile.compare`, with the latest journaled
  lot-ledger set's disposals of that tax year, read through
  `store.db.open_read_only`. It writes nothing and has no fix, adjust or write
  flag. It exits 0 only when at least one row matched and nothing differs, 3
  on any difference (an unmatched row on either side is one), and
  `LOTS_RECONCILE_REFUSAL_EXIT`'s code per refusal: `unknown_export_format`,
  `no_disposals` (none in the tax year), `locked` (store busy), `no_window`
  (no journal or no window), `schema_version` (a journal predating schema
  version 17; its message names the fix) and `no_store`. The ledger holds one
  window's rebuild (spec req 13), so the report names that window and every
  other window that reaches the tax year, whose disposals are not compared.

Strategy lab (strategy-lab spec req 15; plan T111):

- `tradepartner sweep register <file>` registers a sweep file
  (`backtest.sweep.register`) and prints the registration and its variant
  slugs; an unchanged file returns its registration and writes nothing.
- `tradepartner sweep run <slug> [--time-budget-minutes M] [--rerun]
  [--note TEXT]` runs the sweep's planned variants (`backtest.lab.run_sweep`)
  on `settings.store.path` and prints the run's counts and every trial; it
  exits 0 when every trial it opened is `ok`, 1 when any failed or was refused.
- `tradepartner sweep status [<slug>]` prints every sweep's latest
  registration and its state, or one sweep's state with its stale,
  terminal-failed and unrun variants (`store.lab_queries.sweep_state`).
- `tradepartner sweep report <slug>` prints `backtest.sweep_report`'s report.
- `tradepartner sweep promote <slug> --file <path> --reason TEXT` and
  `tradepartner sweep retire <slug> --reason TEXT` record a promotion (with the
  promoted file's registration) or a retirement (`backtest.promotion`).
- `tradepartner lab status` prints `sweep_report.lab_status`.

A refusal of any of these exits 2 with nothing written; on a store without the
lab tables each exits 2 naming the lab migration, while `backtest` and
`hypothesis register` there keep the Phase 3 rules. `backtest <variant-slug>`
records a `refused_variant` trial and exits 2. No lab command takes a store
path, a window, a holdout, gap or synthetic flag, and all of their output is
passed through the `cli_record` fixture scrub.

There is no `--synthetic` flag, no store-path option, and no edit, delete,
unseal, reopen or import command: every run the CLI opens is a non-synthetic
run on the store it is configured for.

Text that can carry an exception's words (run messages and tracebacks) is
passed through the `cli_record` fixture scrub before it is printed.

**Exit codes.** 0 success; 1 a source not `ok`, a failed health check, or no
store; 2 a usage or configuration error found before any work: inconsistent
flags, or a secret the chosen sources need is missing. The missing secret is
named, never shown, and nothing is written.

**Secrets.** The command prints run messages, which `ingest` stores with every
configured secret redacted, and names of variables. It never prints a setting's
value.

`make_app` takes every edge a test replaces (settings, clock, the EDGAR HTTP
client, the price source, the dashboard launcher, the broker export parser,
the `paper` broker factory, the research model client); `main` is the console
script over the real ones.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
import traceback
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import UTC, date, datetime
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Annotated, Any, NoReturn
from zoneinfo import ZoneInfo

import duckdb
import httpx
import polars as pl
import typer

from tradepartner import heartbeat, research_tools
from tradepartner import ingest_maintain as maintain_module
from tradepartner import ops_health as ops_health_module
from tradepartner.action_retract import retract_action
from tradepartner.adapters import alpaca_raw, edgar_raw, fred_raw
from tradepartner.adapters.alpaca_prices import AlpacaPriceSource, FetchBars
from tradepartner.adapters.broker import Broker
from tradepartner.adapters.edgar import parse_sgml_header
from tradepartner.adapters.edgar_source import (
    CENSUS_XML_BYTES_ASSUMED,
    EdgarFilingSource,
    FormsCensus,
    census_filing_index,
)
from tradepartner.adapters.filings import FilingHeader
from tradepartner.adapters.form4_bulk_route import RequestBudgetStopped
from tradepartner.adapters.fred_rates import FredRateSource
from tradepartner.adapters.prices import (
    ActionsReport,
    Bar,
    CorporateAction,
    Merger,
    PriceSource,
    SymbolChange,
)
from tradepartner.adapters.rates import RateSource
from tradepartner.adapters.stamp_repair import ManifestRow
from tradepartner.backfill import (
    BenchmarkSeed,
    HoleFill,
    backfill,
    backfill_benchmark,
    fill_holes,
    refetch_actions,
    span_settings,
)
from tradepartner.backtest import index_check as ic
from tradepartner.backtest import index_check_store as idx
from tradepartner.backtest import lab, promotion, sweep_report
from tradepartner.backtest import sweep as lab_sweep
from tradepartner.backtest.frozen import frozen_values
from tradepartner.backtest.holdout import GAP_THRESHOLD_KEY, Flags, Reasons
from tradepartner.backtest.hypothesis import (
    HypothesisFileError,
    register,
    register_operations_book,
)
from tradepartner.backtest.metrics import METRIC_KEYS
from tradepartner.backtest.run import RunOutcome, run_hypothesis
from tradepartner.calendar import is_session as _is_session
from tradepartner.calendar import session_close as _session_close
from tradepartner.cli_exit_codes import ExitCode, LotsReconcileExit
from tradepartner.cli_record import SCRUBBED, _configured_secrets, scrub_text
from tradepartner.close_gap import close_gaps
from tradepartner.config import Cadence, Settings, clean_message, get_settings
from tradepartner.corpus import departure_fetch
from tradepartner.dashboard import desk_data as picks_desk
from tradepartner.discovery import attribution_cmd as discovery_attribution
from tradepartner.discovery import commands as discovery_commands
from tradepartner.discovery import knowledge_map as discovery_map
from tradepartner.discovery import nightly as discovery_nightly
from tradepartner.discovery import note_cmd as discovery_note
from tradepartner.discovery import records as discovery_records
from tradepartner.diskfloor import ingest_floor_refusal, low_disk_warning
from tradepartner.execution import (
    book_stats,
    exam_ledger,
    lots_reconcile,
    ops,
    paper_message,
    plain,
    reconcile_run,
    waiting,
    window,
)
from tradepartner.execution import check as paper_check
from tradepartner.execution import lock as paper_lock
from tradepartner.execution import report as paper_report
from tradepartner.execution import resume as paper_resume
from tradepartner.execution import run as paper_run
from tradepartner.execution import shakedown as paper_shakedown
from tradepartner.execution import slippage as paper_slippage
from tradepartner.execution import true_up as paper_true_up
from tradepartner.execution.brokers import build_broker
from tradepartner.execution.lock import LockHeld
from tradepartner.execution.lots_reconcile import BrokerLotRow
from tradepartner.execution.lots_reconcile_export import UnknownExportFormat
from tradepartner.execution.lots_reconcile_export import parse_export as parse_broker_export
from tradepartner.execution.reconcile import BREAKS as RECONCILE_BREAKS
from tradepartner.execution.reconcile import FILLS_LAGGING as RECONCILE_FILLS_LAGGING
from tradepartner.execution.reconcile import OK as RECONCILE_OK
from tradepartner.execution.wrapper import CRASH_EXIT_CODE, WRITE_FAILED_EXIT_CODE
from tradepartner.explore import runner as explore_runner
from tradepartner.explore import spec as explore_spec
from tradepartner.health import (
    COVERAGE_REFERENCE_NAMES,
    FIGI_TYPES_DISAGREEMENTS,
    INDEX_MEMBERS_MISSING,
    SESSION_HOLES,
    CoverageReference,
    HealthReport,
    IndexMembersCheck,
    health_report,
    health_verdict,
)
from tradepartner.ingest import (
    SEC_FORMS_SOURCE,
    SOURCES,
    AssetsImport,
    IngestResult,
    RestampResult,
    WindowEarlierOk,
    _read,
    import_assets,
    ingest_actions_backfill,
    ingest_assets,
    ingest_openfigi,
    ingest_rates,
    ingest_sec_forms,
    ingest_sec_forms_current,
    ingest_session,
    ingest_spinoff_backfill,
    manifest_release,
    rates_seeded,
    read_manifest,
    show_ingest_progress,
    statement_backfill_refusal,
)
from tradepartner.netwait import wait_for_hosts
from tradepartner.picks import commands as picks_commands
from tradepartner.picks import guard_cmd as picks_guard_cmd
from tradepartner.picks import ledger_cmd as picks_ledger
from tradepartner.picks import manage as picks_manage
from tradepartner.picks import pack_cmd as picks_pack_module
from tradepartner.picks import shadow_cmd as picks_shadow
from tradepartner.picks.rules import PicksConfig
from tradepartner.picks.rules import Refused as PicksRefused
from tradepartner.progress import (
    StackRequestError,
    read_jobs,
    request_stack,
    stack_dump,
)
from tradepartner.repair import (
    HeaderLookup,
    RepairRefused,
    delete_bars,
    delete_master_rows,
    read_master_manifest,
    repair_rename_listings,
    repair_resolution,
    retract_dividends,
    retract_spinoff_splits,
    store_resolver,
)
from tradepartner.repair_form4_multi_owner import (
    MultiOwnerRepairRefused,
    recheck_form4_multi_owner,
)
from tradepartner.repair_form4_multi_owner import (
    count_candidates as count_form4_multi_owner,
)
from tradepartner.repair_form4_multi_owner import (
    manifest_digest as form4_multi_owner_manifest_digest,
)
from tradepartner.repair_form4_multi_owner import (
    repair_form4_multi_owner as apply_form4_multi_owner_repair,
)
from tradepartner.repair_form4_roles import (
    RoleRepairRefused,
)
from tradepartner.repair_form4_roles import (
    build_manifest as build_form4_roles_manifest,
)
from tradepartner.repair_form4_roles import (
    repair_form4_roles as apply_form4_roles_repair,
)
from tradepartner.repair_form4_titles import (
    TitleRepairRefused,
)
from tradepartner.repair_form4_titles import (
    build_manifest as build_form4_titles_manifest,
)
from tradepartner.repair_form4_titles import (
    manifest_sha256 as form4_titles_manifest_sha256,
)
from tradepartner.repair_form4_titles import (
    repair_form4_titles as apply_form4_titles_repair,
)
from tradepartner.repair_restore import repair_restore
from tradepartner.research import (
    EVERY_ROW_SPLITS,
    DatasetChanged,
    RunHandle,
    datafiles,
    load_dataset,
)
from tradepartner.research.event_study.run import run_study
from tradepartner.research.event_study.stats import thin_window_reason
from tradepartner.research.experiment import (
    SPLITS,
    ExperimentFileError,
    _read_tabular,
    check_declared_event_span,
    check_sealed_split_has_period,
    effective_sealed_splits,
    event_span,
    hash_export,
    hash_file,
    load_split_assignment,
    parse_experiment_file,
    read_event_column,
    split_event_spans,
)
from tradepartner.research.gates import Flags as ResearchFlags
from tradepartner.research.gates import Reasons as ResearchReasons
from tradepartner.research.interrupt_guard import run_with_sigint_ignored
from tradepartner.research.labeling import frame as labeling_frame
from tradepartner.research.labeling import gold, job, review, scoring
from tradepartner.research.labeling.questions import DEFAULT_OPTION_SET, REVERSED_OPTION_SET
from tradepartner.retract import RetractRefused, master_retract
from tradepartner.store import (
    archive_cmd,
    journal,
    lab_queries,
    lab_registry,
    lab_schema,
    registry,
    research,
    schema,
)
from tradepartner.store import backup as store_backup_module
from tradepartner.store import migrate as store_migrate
from tradepartner.store import stale_keys as stale_keys_module
from tradepartner.store.asof import ASSETS_SOURCE, prices_as_of
from tradepartner.store.db import (
    StoreLockedError,
    open_for_write,
    open_read_only,
    utc_now,
)
from tradepartner.store.lab_schema import LabNotInitialised
from tradepartner.store.release_coverage import (
    ReleaseCoverageError,
    failing,
    format_loss,
    release_coverage,
)
from tradepartner.timeutil import ensure_tz_aware_utc

USAGE_ERROR = ExitCode.USAGE
_ResearchJsonOpt = Annotated[bool, typer.Option("--json", help="print JSON instead of text")]
_ResearchRunOpt = Annotated[str | None, typer.Option(help="tie this read to a run (a slug)")]
DASHBOARD_APP = Path(__file__).resolve().parent / "dashboard" / "app.py"
#: The review page (C10) `research gold` and `research review` launch: a path, never
#: an import, since importing a Streamlit script runs it.
REVIEW_PAGE = Path(__file__).resolve().parent / "research" / "labeling" / "review_page.py"
#: Hosts a Streamlit page may be served under; passed as repeated `--server.allowedHosts`
#: so a rebound hostname is refused (#3588).
_LOOPBACK_HOSTS = ("localhost", "127.0.0.1")
_LOOPBACK_HOST_FLAGS = tuple(
    part for host in _LOOPBACK_HOSTS for part in ("--server.allowedHosts", host)
)
#: Relative path-shaped settings resolve against the project root (config.py).
PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: The T11h count `ingest` appends to an EDGAR run message.
_QUARANTINED = re.compile(r"\bquarantined: (\d+)\b")

#: Help panel titles for the top-level command groups (issue #3592).
HELP_PANELS = (
    "Daily",
    "Research and lab",
    "Data checks (read-only)",
    "Store and archive",
    "Data repair (one-off; follow the runbook)",
)

#: Mapping from top-level command/sub-app name to its panel.
_PANEL_BY_COMMAND = {
    # Daily
    "ingest": "Daily",
    "health": "Daily",
    "dashboard": "Daily",
    "paper": "Daily",
    "jobs": "Daily",
    "picks": "Daily",
    # Research and lab
    "backtest": "Research and lab",
    "trials": "Research and lab",
    "trial-reproduce": "Research and lab",
    "experiments": "Research and lab",
    "exposures": "Research and lab",
    "hypothesis": "Research and lab",
    "decision": "Research and lab",
    "sweep": "Research and lab",
    "lab": "Research and lab",
    "experiment": "Research and lab",
    "exposure": "Research and lab",
    "dataset": "Research and lab",
    "corpus": "Research and lab",
    "research": "Research and lab",
    "analyst": "Research and lab",
    "discovery": "Research and lab",
    "explore": "Research and lab",
    # Data checks (read-only)
    "index-check": "Data checks (read-only)",
    "identity-check": "Data checks (read-only)",
    "close-gap": "Data checks (read-only)",
    "stale-keys": "Data checks (read-only)",
    "export": "Data checks (read-only)",
    "data": "Data checks (read-only)",
    # Store and archive
    "store": "Store and archive",
    "archive": "Store and archive",
    # Data repair (one-off; follow the runbook)
    "backfill-benchmark": "Data repair (one-off; follow the runbook)",
    "maintain": "Data repair (one-off; follow the runbook)",
    "repair-resolution": "Data repair (one-off; follow the runbook)",
    "repair-bars": "Data repair (one-off; follow the runbook)",
    "recheck-form4-multi-owner": "Data repair (one-off; follow the runbook)",
    "repair-form4-multi-owner": "Data repair (one-off; follow the runbook)",
    "repair-form4-roles": "Data repair (one-off; follow the runbook)",
    "build-form4-roles-manifest": "Data repair (one-off; follow the runbook)",
    "repair-form4-titles": "Data repair (one-off; follow the runbook)",
    "build-form4-titles-manifest": "Data repair (one-off; follow the runbook)",
    "repair-dividends": "Data repair (one-off; follow the runbook)",
    "refetch-actions": "Data repair (one-off; follow the runbook)",
    "repair-spinoff-splits": "Data repair (one-off; follow the runbook)",
    "spinoff-backfill": "Data repair (one-off; follow the runbook)",
    "repair-rename-listings": "Data repair (one-off; follow the runbook)",
    "repair-restore": "Data repair (one-off; follow the runbook)",
    "spinoff-allocation": "Data repair (one-off; follow the runbook)",
    "action-retract": "Data repair (one-off; follow the runbook)",
    "delete-master-rows": "Data repair (one-off; follow the runbook)",
    "master-retract": "Data repair (one-off; follow the runbook)",
}

Clock = Callable[[], datetime]
Launcher = Callable[[list[str]], int]


class StorePriceSource(PriceSource):
    """An `AlpacaPriceSource` whose `ListingResolver` is built from the
    store's listings known at the first fetch, not when the run starts,
    with the `registrant_evidence` of the facts and listing ends known then.

    `ingest` fetches prices only after the EDGAR chunk has committed, so on a
    first run the listings the resolver needs do not exist until then. The
    resolver is built once and kept for the rest of the run (a backfill's
    months reuse it). `fetch_bars` and `fetch_actions` default to
    `alpaca_raw` with this command's settings."""

    def __init__(
        self,
        settings: Settings,
        *,
        clock: Clock = utc_now,
        fetch_bars: FetchBars | None = None,
        fetch_actions: Callable[[list[str], date, date], Any] | None = None,
        fill_handovers: bool = False,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._fill_handovers = fill_handovers  # #1314: `--fill-holes` lands rule-8 bars
        self._fetch_bars = fetch_bars or (
            lambda symbols, start, end, *, asof=None: alpaca_raw.daily_bars(
                symbols, start, end, asof=asof, settings=settings, clock=clock
            )
        )
        self._fetch_actions = fetch_actions or (
            lambda symbols, start, end: alpaca_raw.corporate_actions(
                symbols, start, end, settings=settings
            )
        )
        self._inner: AlpacaPriceSource | None = None

    def _source(self) -> AlpacaPriceSource:
        if self._inner is None:
            at = ensure_tz_aware_utc(self._clock(), field_name="clock()")
            with _read(self._settings) as conn:  # waits out a writer like ingest's reads
                resolver = store_resolver(conn, at, self._settings)  # #793 evidence included
            self._inner = AlpacaPriceSource(
                resolver,
                fetch_bars=self._fetch_bars,
                fetch_actions=self._fetch_actions,
                settings=self._settings,
                fill_handovers=self._fill_handovers,
            )
        return self._inner

    def bars(self, security_ids: Sequence[str], start: date, end: date) -> list[Bar]:
        """`AlpacaPriceSource.bars` over the store's listings."""
        return self._source().bars(security_ids, start, end)

    def corporate_actions(
        self, security_ids: Sequence[str], start: date, end: date
    ) -> list[CorporateAction]:
        """`AlpacaPriceSource.corporate_actions` over the store's listings."""
        return self._source().corporate_actions(security_ids, start, end)

    def symbol_changes(
        self, security_ids: Sequence[str], start: date, end: date
    ) -> list[SymbolChange]:
        """`AlpacaPriceSource.symbol_changes` over the store's listings."""
        return self._source().symbol_changes(security_ids, start, end)

    def mergers(self, start: date, end: date) -> list[Merger]:
        """`AlpacaPriceSource.mergers` over the store's listings (#1762)."""
        return self._source().mergers(start, end)

    # Read-only on purpose: the report always comes from the inner source,
    # so the base's writable attribute is narrowed to a property (#3631).
    @property
    def last_actions_report(self) -> ActionsReport | None:  # type: ignore[override]
        """The inner source's latest actions report, `None` before a fetch."""
        return None if self._inner is None else self._inner.last_actions_report

    def resolution_summary(self) -> str:
        """`AlpacaPriceSource.resolution_summary`, `""` before the first fetch."""
        return "" if self._inner is None else self._inner.resolution_summary()


def _blank(value: Any) -> bool:
    return value is None or not value.get_secret_value().strip()


def _missing_secrets(settings: Settings, source: str) -> list[str]:
    """Names of the secrets the chosen sources need and do not have."""
    missing: list[str] = []
    if source in ("all", "edgar") and _blank(settings.sec_edgar_user_agent):
        missing.append("SEC_EDGAR_USER_AGENT")
    if source in ("all", "alpaca", ASSETS_SOURCE):
        if _blank(settings.alpaca_api_key):
            missing.append("ALPACA_API_KEY")
        if _blank(settings.alpaca_api_secret):
            missing.append("ALPACA_API_SECRET")
    if source == "fred" and _blank(settings.fred_api_key):
        missing.append("FRED_API_KEY")
    return missing


def _fail(message: str, code: ExitCode | LotsReconcileExit) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(code)


def _resolve_book(settings: Settings, book: str | None) -> str:
    """`lock.resolve_book`, its refusal (book `sandbox` on a store that is not a temp
    copy) a usage error (2) before any broker or lock is built."""
    try:
        return paper_lock.resolve_book(settings, book)
    except ValueError as exc:
        raise _fail(_scrubbed(f"--book: {exc}", settings), USAGE_ERROR) from exc


def _print_result(result: IngestResult) -> None:
    for run in result.runs:
        typer.echo(
            f"{run.source}: {run.status}, {run.rows_added} rows, "
            f"cursor {run.chunk_cursor}: {run.message}"
        )


def _print_import(result: AssetsImport) -> None:
    """An `--import-dir` run: each applied file's run line, then the counts
    and one line per refused file (each is the owner's to look at)."""
    _print_result(IngestResult(result.runs))
    applied = sum(run.status == "ok" for run in result.runs)
    typer.echo(
        f"{ASSETS_SOURCE} import: {applied} applied, {len(result.skipped)} skipped "
        f"(at or before the latest observation), {len(result.refused)} refused"
    )
    for name in result.skipped:
        typer.echo(f"skipped {name}")
    for name, why in result.refused:
        typer.echo(f"refused {name}: {why}")


def _print_restamp(result: RestampResult, *, committed: bool) -> None:
    """A restamp's counts, then every refused CIK on its own line (#1382:
    each needs an owner decision). Printed after the run, saying when the
    chunk rolled back (a dry run or a failed run) so no count is taken as
    written."""
    moved = ", ".join(f"{table} {count}" for table, count in result.moved.items())
    state = "" if committed else " (rolled back: nothing written)"
    typer.echo(
        f"restamp{state}: {result.changes} changes; moved {moved}; refused {len(result.refused)}"
    )
    for cik, why in sorted(result.refused.items()):
        typer.echo(f"restamp refused {cik}: {why}")


def _print_holes(result: HoleFill) -> None:
    """Any run rows (a real run's months, or a locked store), then a dry
    run's holes: the summary and one line per security; or a real run's
    holes not fetched per reason and its named securities with no hole
    fetched."""
    for run in result.runs:
        typer.echo(
            f"{run.source}: {run.status}, {run.rows_added} rows, "
            f"cursor {run.chunk_cursor}: {run.message}"
        )
    if result.dry_run and result.exit_code == 0:
        typer.echo(f"alpaca: holes as of now: {result.summary()}")
        for line in result.lines():
            typer.echo(line)
        return
    if not result.runs:
        typer.echo("alpaca: no holes to fill")
    if result.dropped:
        typer.echo(f"alpaca: {result.dropped_note().removeprefix('; ')}")
    for named in result.named:
        typer.echo(f"  {named.security_id}: not fetched, {named.reason}")


class _NoPrices(PriceSource):
    """The price source of a hole-fill dry run, which fetches nothing."""

    def bars(self, security_ids: Sequence[str], start: date, end: date) -> list[Bar]:
        raise RuntimeError("a hole-fill dry run fetches no bars")

    def corporate_actions(
        self, security_ids: Sequence[str], start: date, end: date
    ) -> list[CorporateAction]:
        raise RuntimeError("a hole-fill dry run fetches no actions")


def _store_missing(settings: Settings) -> typer.Exit | None:
    if Path(settings.store.path).exists():
        return None
    return _fail(
        f"no store at {settings.store.path}; run `tradepartner ingest` first", ExitCode.FAILED
    )


def _quarantined(report: HealthReport) -> int:
    """The quarantined count on the latest EDGAR run row, 0 if it names none."""
    for status in report.ingests:
        if status.source == "edgar" and status.latest_message:
            found = _QUARANTINED.findall(status.latest_message)
            return int(found[-1]) if found else 0
    return 0


def _print_borrow(report: HealthReport) -> None:
    """The borrow block (#1506, T171e): counts, the latest observation, the
    shortable and ETB counts at it, the last run, then each warning."""
    b = report.borrow
    observed = b.latest_observation.isoformat() if b.latest_observation else "none"
    known = b.latest_known_at.isoformat() if b.latest_known_at else "none"
    at_it = (
        f"; at it {b.shortable} shortable, {b.easy_to_borrow} easy_to_borrow (active)"
        if b.latest_observation is not None
        else ""
    )
    typer.echo(
        f"borrow status: {b.rows} rows, {b.assets} assets; latest observation {observed}, "
        f"latest known_at {known}{at_it}"
    )
    counts = ", ".join(f"{k} {v}" for k, v in sorted(b.run_counts.items())) or "none"
    typer.echo(f"  last {ASSETS_SOURCE} run: {b.last_run_status or 'never'}; {counts}")
    for warning in b.warnings:
        typer.echo(f"  warning: {warning}")


def _print_figi_types(report: HealthReport) -> None:
    """The `figi_types` block (#1713, T189c): the named type mismatches, both
    ways with both types, then the verdict line (its unmapped count)."""
    block = report.figi_types
    typer.echo(f"figi types: {block.verdict}")
    for row in block.rows.iter_rows(named=True):
        title = "" if row["class_title"] is None else f" ({row['class_title']})"
        typer.echo(
            f"  {row['security_id']} {row['ticker']}{title}: "
            f"ours {row['ours']}, OpenFIGI {row['figi_type']}"
        )


#: How many `figi_identity` rows each kind shows in `health` (T399, #3437).
_FIGI_ROWS_SHOWN = 3


def _print_figi_identity(report: HealthReport) -> None:
    """The `figi_identity` block (plan T399, #3437): the counts by kind, the
    first rows of each kind, then the cannot-check lines."""
    block = report.figi_identity
    typer.echo(f"figi identity: {block.verdict}")
    counts = ", ".join(f"{kind} {n}" for kind, n in block.counts.items())
    typer.echo(f"  {counts}")
    for kind in block.counts:
        rows = block.rows.filter(pl.col("kind") == kind).head(_FIGI_ROWS_SHOWN)
        for row in rows.iter_rows(named=True):
            arrow = "successor of" if kind == "successor_share_class_differs" else "<->"
            other = f" {arrow} {row['other_id']}" if row["other_id"] else ""
            detail = f"{row['field']} {row['value']}"
            if row["other_value"] and row["other_value"] != row["value"]:
                detail += f" vs {row['other_value']}"
            if row["cik"]:
                ciks = row["cik"]
                if row["other_cik"] and row["other_cik"] != row["cik"]:
                    ciks += f"/{row['other_cik']}"
                detail += f" (cik {ciks})"
            if row["ticker"]:
                detail += f" ({row['ticker']} {row['exchange']})"
            typer.echo(f"  {kind} {row['security_id']}{other}: {detail}")
    for line in block.cannot_check:
        typer.echo(f"  cannot check: {line}")


def _print_mergers(report: HealthReport) -> None:
    """The report-only mergers block (#1762, T248e; printed since #3215)."""
    echo = typer.echo
    mergers = report.mergers
    kinds = ", ".join(f"{kind} {n}" for kind, n in mergers.rows_by_kind.items())
    latest = mergers.latest_known_at.isoformat() if mergers.latest_known_at else "never"
    runs = ", ".join(f"{k} {v}" for k, v in sorted(mergers.run_counts.items())) or "never"
    echo(f"mergers: {kinds}; latest known at {latest}; last run: {runs}")
    echo(f"  merger conflicts: {mergers.conflicts.height}")
    for row in mergers.conflicts.iter_rows(named=True):
        echo(f"    {row['security_id']} effective {row['effective_date']}: {', '.join(row['ids'])}")
    after = mergers.after_effective
    echo(f"  acquirees with a bar after their effective date: {after.height}")
    for row in after.iter_rows(named=True):
        echo(
            f"    {row['security_id']} effective {row['effective_date']}: "
            f"{row['bars']} bars, last {row['last_bar']} ({row['kind']})"
        )


def _print_report(report: HealthReport) -> None:
    echo = typer.echo
    echo(f"health at {report.t.isoformat()} (session {report.session.isoformat()})")
    echo("last ingest per source:")
    for s in report.ingests:
        last_ok = s.last_ok_finished_at.isoformat() if s.last_ok_finished_at else "never"
        echo(f"  {s.source}: last ok {last_ok} (cursor {s.last_ok_cursor})")
        if s.latest_status is not None:
            echo(f"    latest: {s.latest_status}: {s.latest_message}")
    if report.incremental_edgar.warnings:
        echo("incremental EDGAR:")
        for warning in report.incremental_edgar.warnings:
            echo(f"  warning: {warning}")
    c = report.coverage
    echo(
        f"coverage: {len(c.live) - len(c.missing)} of {len(c.live)} live names "
        f"have a bar at {c.session.isoformat()} ({c.share:.1%}); bars from {c.first_bar} "
        f"to {c.last_bar} for {c.names_with_bars} names"
    )
    if c.missing:
        echo(f"  missing: {', '.join(c.missing)}")
    if c.no_symbol:
        echo(f"  missing, no Alpaca symbol ({len(c.no_symbol)}): {', '.join(c.no_symbol)}")
    if c.stale:
        echo(f"  missing, stale listings ({len(c.stale)}): {', '.join(c.stale)}")
        rest = len(c.live) - len(c.stale)
        echo(f"  less stale listings: {rest - len(c.missing) + len(c.stale)} of {rest} have a bar")
    for bucket, ids in c.excluded.items():
        echo(f"  not counted, {bucket} ({len(ids)}): off the ingest's exchange list")
    echo(
        f"gaps: {report.gaps.names_with_gaps} names, "
        f"{report.gaps.missing_sessions} missing sessions"
    )
    _print_session_holes(report)
    if report.clock_suspect_sec_forms:
        echo(
            "clock-suspect ownership rows (read at the filing-date close, #3864): "
            + ", ".join(f"{k} {v}" for k, v in report.clock_suspect_sec_forms.items())
        )
    gap = report.survivorship
    echo(
        f"survivorship gap: {gap.missing.height} names missing, "
        f"{gap.count_share:.1%} by count, {gap.size_share:.1%} by size; "
        f"{len(gap.unclassifiable)} unclassifiable, "
        f"{len(gap.truncated_history)} truncated history, "
        f"{len(gap.stale_shares)} stale shares, "
        f"{gap.stale_listings.height} stale listings"
    )
    u = report.unclassifiable
    echo(f"unclassifiable: {len(u.unclassifiable)}; unclassified: {len(u.unclassified)}")
    echo(
        f"snapshot_static reliance: {report.static_reliance.count} "
        f"{report.static_reliance.by_table}"
    )
    echo(f"delisted names: {report.delisted.count}")
    for row in report.delisted.frame.iter_rows(named=True):
        echo(f"  {row['security_id']} {row['ticker']} {row['exchange']} ended {row['end_session']}")
    reopened = report.listed_without_bars
    echo(f"listed with no bars after a Form 25: {reopened.count}")
    for row in reopened.frame.iter_rows(named=True):
        echo(
            f"  {row['security_id']} {row['ticker']} {row['exchange']} from {row['valid_from']} "
            f"(form {row['delisting_form']} effective {row['delisting_effective_on']})"
        )
    spliced = report.spliced
    echo(f"spliced series (a jump across a bar gap): {spliced.count}")
    for row in spliced.frame.iter_rows(named=True):
        echo(
            f"  {row['security_id']} {row['prev_session']} {row['prev_close']} -> "
            f"{row['session']} {row['close']} (x{row['ratio']:.2f}, "
            f"{row['gap_sessions']} sessions without a bar)"
        )
    jumps = report.price_jumps
    shown = "" if jumps.before is None else f" before {jumps.before.isoformat()}"
    echo(f"price jumps{shown}: {jumps.pending.height} to review, {jumps.frame.height} in all")
    for row in jumps.pending.iter_rows(named=True):
        echo(
            f"  {row['security_id']}@{row['session']} {row['prev_close']} -> {row['close']} "
            f"(x{row['ratio']:.2f} since {row['prev_session']})"
        )
    outliers = report.shares_outliers
    shown = "" if outliers.before is None else f" before {outliers.before.isoformat()}"
    echo(
        f"shares outliers{shown}: {outliers.pending.height} to review, "
        f"{outliers.frame.height} in all"
    )
    for row in outliers.pending.iter_rows(named=True):
        why = (
            "not a share count"
            if row["ratio"] is None
            else f"x{row['ratio']:.4g} over {row['baseline_value']:.0f} "
            f"as of {row['baseline_as_of']}"
        )
        echo(f"  {row['security_id']}@{row['as_of_date']} {row['value']:.0f} ({why})")
    cap_jumps = report.shares_cap_jumps
    shown = "" if cap_jumps.before is None else f" before {cap_jumps.before.isoformat()}"
    echo(f"shares cap jumps{shown}: {cap_jumps.frame.height} to review")
    for row in cap_jumps.frame.iter_rows(named=True):
        echo(
            f"  {row['security_id']}@{row['as_of_date']} {row['value']:.0f} "
            f"(cap x{row['cap'] / row['prev_cap']:.3g} over {row['prev_as_of']})"
        )
    pairs = report.accepted_same_day_pairs.frame
    echo(f"accepted same-day pairs: {pairs.height}")
    for row in pairs.iter_rows(named=True):
        echo(f"  {row['security_id']}@{row['valid_from']} {row['ticker']}/{row['next_ticker']}")
    _print_duplicate_dividends(report)
    _print_successor_chains(report)
    _print_borrow(report)
    _print_mergers(report)
    if report.delisting_reasons is not None:
        for line in report.delisting_reasons.lines():
            echo(line)
    _print_figi_types(report)
    _print_figi_identity(report)
    echo(f"settings: {report.settings}")
    _print_coverage_reference(report.coverage_reference)
    echo("integrity:")
    for check in report.integrity:
        verdict = "pass" if check.passed else f"FAIL ({check.violations.height} rows)"
        if (
            check.rule == "duplicate_dividends"
            and check.passed
            and report.duplicate_dividends.pending
        ):
            verdict += f" ({len(report.duplicate_dividends.pending)} pending repair)"
        echo(f"  {check.rule}: {verdict}")
        if check.rule == "chain_not_reviewed":
            for row in check.violations.iter_rows(named=True):
                echo(f"    {row['predecessor_id']} -> {row['successor_id']}: {row['detail']}")
    echo(f"  {COVERAGE_REFERENCE_NAMES}: {_coverage_verdict(report.coverage_reference)}")
    echo(f"  {INDEX_MEMBERS_MISSING}: {_index_verdict(report.coverage_reference)}")
    echo(f"  {FIGI_TYPES_DISAGREEMENTS}: {report.figi_types.verdict}")


def _print_duplicate_dividends(report: HealthReport) -> None:
    """The `duplicate_dividends` block's accepted and unresolved keys (#1613,
    T186b), each shown, never hidden; the pending count is `health`'s warning."""
    block = report.duplicate_dividends
    for label, groups in (
        ("accepted equal-amount dividend pairs", block.accepted),
        ("unresolved equal-amount dividend pairs", block.unresolved),
    ):
        typer.echo(f"{label}: {len(groups)}")
        for g in groups:
            ticker = g.reviewed.ticker if g.reviewed is not None and g.reviewed.ticker else "-"
            ids = ", ".join(i.source_action_id for i in (*g.identities, *g.legs))
            typer.echo(f"  {g.security_id}@{g.ex_date} {ticker} {g.amount!r} ({ids})")


def _print_successor_chains(report: HealthReport) -> None:
    """The `successor_chains` block (#1922, T187c): each live chain with its
    hand-over day and close ratio, the predecessor facts dated after the
    hand-over, and the latest EDGAR run's candidates beside them. The price
    breaks are the command's warning, not a failure."""
    block = report.successor_chains
    typer.echo(f"successor chains: {block.count} live" if block.count else "successor chains: none")
    for row in block.frame.iter_rows(named=True):
        ratio = "no ratio (a close is missing)" if row["ratio"] is None else f"{row['ratio']:.2f}"
        handover = "none" if row["handover"] is None else row["handover"].isoformat()
        typer.echo(
            f"  {row['predecessor_id']} -> {row['successor_id']}: handed over {handover}, "
            f"close ratio {ratio} ({row['evidence_form']} {row['evidence_accession']})"
        )
    for fact in block.predecessor_facts.iter_rows(named=True):
        typer.echo(
            f"  {fact['predecessor_id']} {fact['fact_name']} {fact['value']:.0f} "
            f"as of {fact['as_of_date']} (dated after the hand-over)"
        )
    if block.candidates:
        typer.echo(
            f"chain candidates from the latest EDGAR run: {len(block.candidates)}: "
            f"{', '.join(block.candidates)}"
        )
    else:
        typer.echo("chain candidates from the latest EDGAR run: none")


def _coverage_verdict(block: CoverageReference | None) -> str:
    """`coverage_reference_names`' line: never a pass the block did not check."""
    if block is None:
        return "not computed (run with --coverage)"
    if block.failed and not block.check_enabled:
        return f"{block.verdict}: coverage.check_enabled is off"
    return block.verdict


def _index_verdict(block: CoverageReference | None) -> str:
    """`index_members_missing`' line: never a pass the block did not check."""
    if block is None:
        return "not computed (run with --coverage)"
    if block.index_members is None:
        return "off (coverage.index_members)"
    return block.index_members.verdict


def _print_coverage_reference(block: CoverageReference | None) -> None:
    echo = typer.echo
    if block is None:
        echo("coverage reference: not computed (run with --coverage)")
        return
    mode = "check" if block.check_enabled else "report-only"
    echo(f"coverage reference ({mode}): {block.samples.height} sample sessions")
    for row in block.samples.iter_rows(named=True):
        echo(
            f"  {row['session']}: {row['members']} members; "
            f"{row['reference_missing']} of {row['references']} reference names missing; "
            f"{row['late_known']} of {row['listed']} listed names late-known "
            f"({row['late_share']:.1%})"
        )
    for row in block.reference_missing.iter_rows(named=True):
        rule = "" if row["rule_name"] is None else f"rule {row['rule_name']}, "
        echo(
            f"  missing {row['session']} {row['cik']}:{row['ticker']} "
            f"({row['security_id'] or '-'}): {rule}{row['reason']}"
        )
    ratio = "n/a" if block.member_ratio is None else f"{block.member_ratio:.2f}"
    echo(f"  snapshot CIKs on universe exchanges: {block.snapshot_ciks}; member ratio {ratio}")
    _print_index_members(block.index_members)


def _print_index_members(index: IndexMembersCheck | None) -> None:
    """The answer-key check's two lines (#1682, T189b): the key's SHA from the
    report, the per-session counts, then the misses by bucket with their names."""
    echo = typer.echo
    if index is None:
        echo("  index members: off (coverage.index_members)")
        return
    if index.error is not None:
        echo(f"  index members: {index.verdict}")
        return
    counted = index.samples.filter(~pl.col("beyond_key"))
    beyond = index.samples.height - counted.height
    hits, members = int(counted["hits"].sum()), int(counted["members"].sum())
    share = f"{hits / members:.1%}" if members else "n/a"
    echo(
        f"  index members (key {index.commit} through {index.through}): "
        f"{counted.height} sessions checked, {beyond} beyond the key; "
        f"{hits} of {members} hits ({share}); {index.verdict}"
    )
    buckets: dict[str, list[str]] = defaultdict(list)
    for row in index.misses.iter_rows(named=True):
        buckets[row["bucket"]].append(row["ticker"])
    parts = [
        f"{bucket} {len(names)} member-sessions, {len(set(names))} names "
        f"({', '.join(sorted(set(names)))})"
        for bucket, names in sorted(buckets.items(), key=lambda item: (-len(item[1]), item[0]))
    ]
    echo(f"  index misses by bucket: {'; '.join(parts) if parts else 'none'}")


def _print_session_holes(report: HealthReport) -> None:
    """#1575: the `session_holes` rule's findings, one line per hole session
    with the row count that makes it one and the previous session's count.
    Nothing is printed while the rule passes, and the rule itself is listed
    with the others under `integrity`."""
    check = next((c for c in report.integrity if c.rule == SESSION_HOLES), None)
    if check is None or check.violations.is_empty():
        return
    echo = typer.echo
    echo(f"session holes: {check.violations.height} in the universe history window")
    for row in check.violations.iter_rows(named=True):
        echo(
            f"  {row['session']}: {row['rows']} rows "
            f"(previous {row['previous_session']}: {row['previous_rows']})"
        )


def _export(conn: duckdb.DuckDBPyConnection, out_dir: Path, settings: Settings) -> list[str]:
    tables = [
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_type = 'BASE TABLE' ORDER BY table_name"
        ).fetchall()
    ]
    if out_dir.exists() and not out_dir.is_dir():
        raise _fail(
            _scrubbed(f"{out_dir} exists and is not a directory", settings), ExitCode.FAILED
        )
    targets = {table: out_dir / f"{table}.parquet" for table in tables}
    clash = sorted(str(p) for p in targets.values() if p.exists() or p.is_symlink())
    if clash:
        raise _fail(
            _scrubbed(f"refusing to overwrite: {', '.join(clash)}", settings), ExitCode.FAILED
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    for table, path in targets.items():
        name = table.replace('"', '""')
        literal = str(path).replace("'", "''")
        conn.execute(f"COPY (SELECT * FROM \"{name}\") TO '{literal}' (FORMAT parquet)")
    return tables


# --- Phase 3: backtest, hypothesis register, trials, decision (plan T42) ------------

#: `backtest`'s exit code per trial status (spec req 16): 0 ok, 1 failed, 2 refused.
STATUS_EXIT: dict[str, ExitCode] = {
    "ok": ExitCode.OK,
    "failed": ExitCode.FAILED,
    "refused_window": USAGE_ERROR,
    "refused_holdout": USAGE_ERROR,
    "refused_gap": USAGE_ERROR,
    "refused_variant": USAGE_ERROR,
}
_REGISTERED_BY = "owner"
_SERIES_ORDER = ("strategy", "SPY", "MTUM")
#: The metrics shown per cost level, strategy series only.
_LEVEL_METRICS = ("cagr", "sharpe_annual", "excess_cagr_spy", "max_drawdown", "cost_drag")


def _close_source(source: object) -> None:
    """Release a store connection a filing source opened, when it has one."""
    try:
        close = source.close  # type: ignore[attr-defined]
    except AttributeError:
        return  # a fixture source holds no store handle
    close()


def _scrubbed(text: str, settings: Settings) -> str:
    """`text` with every configured secret, email and key-shaped token replaced,
    by the `cli_record` fixture scrub, for text that can carry an exception's words."""
    return scrub_text(text, secrets=_configured_secrets(settings))[0]


def _input_fail(message: str, settings: Callable[[], Settings]) -> typer.Exit:
    """A usage error (exit 2) whose message echoes the caller's own raw input, printed
    through the `cli_record` scrub so a pasted secret is not echoed (#3191). Settings
    are read only on this error path, so a bad value is still refused before any."""
    return _fail(_scrubbed(message, settings()), USAGE_ERROR)


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


def _bps(level: float) -> str:
    return f"{level:g} bps"


def _parse_day(flag: str, value: str | None, settings: Callable[[], Settings]) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise _input_fail(f"{flag} must be YYYY-MM-DD, got {value!r}", settings) from None


def _filing_headers(settings: Settings, client: httpx.Client | None) -> HeaderLookup:
    """`repair.HeaderLookup` over EDGAR: the filing's SGML header under the
    CIK's archive path (`edgar.header_bytes`, then `edgar.stamp_header_bytes`
    when cut short), parsed for that CIK, each read once; a 404 or 410, or a
    header longer than both, is a `ValueError`."""

    read: dict[tuple[str, str], FilingHeader] = {}

    def lookup(cik: str, accession: str) -> FilingHeader:
        if (cik, accession) in read:
            return read[(cik, accession)]
        text = ""
        for size in (settings.edgar.header_bytes, settings.edgar.stamp_header_bytes):
            try:
                text = edgar_raw.filing_sgml_header(
                    cik, accession, header_bytes=size, settings=settings, client=client
                )
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                if code in (404, 410):
                    raise ValueError(f"EDGAR has no {accession} under CIK {cik} ({code})") from None
                raise
            if "</SEC-HEADER>" in text:
                break
        if "</SEC-HEADER>" not in text:
            raise ValueError(
                f"{accession}'s SGML header is longer than edgar.stamp_header_bytes "
                f"({settings.edgar.stamp_header_bytes}); raise it and run again"
            )
        header = read[(cik, accession)] = parse_sgml_header(text, cik)
        return header

    return lookup


def _blank_text(value: str | None) -> bool:
    return value is None or not value.strip()


def _repair_expect(
    dry_run: bool, bar_rows: int | None, action_rows: int | None, release: str | None
) -> tuple[int, int] | None:
    """A real repair's `expect` from the dry run's counts, or a usage error when a
    count or the release name is missing (#819; data-foundation plan T140c)."""
    if dry_run:
        return None
    if bar_rows is None or action_rows is None:
        raise _fail(
            "run --dry-run first, then pass its counts as --expect-bar-rows and "
            "--expect-action-rows",
            USAGE_ERROR,
        )
    if _blank_text(release):
        raise _fail(
            "a repair writes only inside a data release: pass --release <name>", USAGE_ERROR
        )
    return (bar_rows, action_rows)


def _row(conn: duckdb.DuckDBPyConnection, table: str, trial_id: int) -> dict[str, Any] | None:
    cursor = conn.execute(f"SELECT * FROM {table} WHERE trial_id = ?", [trial_id])
    names = [d[0] for d in cursor.description]
    row = cursor.fetchone()
    return None if row is None else dict(zip(names, row, strict=True))


def _print_trial(conn: duckdb.DuckDBPyConnection, outcome: RunOutcome, settings: Settings) -> None:
    """The trial id and status, its message, and for `ok` the metrics table, the
    per-level table, the gap maxima and the flags (spec req 16)."""
    trial = _row(conn, "trials", outcome.trial_id) or {}
    result = _row(conn, "trial_results", outcome.trial_id) or {}
    typer.echo(f"trial {outcome.trial_id}: {outcome.status}")
    if result.get("message"):
        typer.echo(f"  {_scrubbed(str(result['message']), settings)}")
    typer.echo(
        f"  kind {trial.get('kind')}, window {trial.get('start_session')} to "
        f"{trial.get('end_session')}"
    )
    if outcome.status != "ok":
        return
    hypothesis = registry.get_hypothesis_by_id(conn, int(trial["hypothesis_id"]))
    base = float(frozen_values(hypothesis)[registry.BASE_COST_KEY])
    rows = conn.execute(
        "SELECT series, cost_per_side_bps, metric, value FROM trial_metrics WHERE trial_id = ?",
        [outcome.trial_id],
    ).fetchall()
    values = {(s, float(level), m): v for s, level, m, v in rows}
    metrics = [m for m in METRIC_KEYS if any(k[2] == m for k in values)]
    width = max(len(m) for m in metrics) if metrics else 6
    typer.echo(f"metrics at the base cost, {_bps(base)} per side:")
    typer.echo(f"  {'metric':<{width}}  " + "  ".join(f"{s:>10}" for s in _SERIES_ORDER))
    for metric in metrics:
        cells = "  ".join(f"{_fmt(values.get((s, base, metric))):>10}" for s in _SERIES_ORDER)
        typer.echo(f"  {metric:<{width}}  {cells}")
    levels = sorted({k[1] for k in values})
    typer.echo("strategy per cost level:")
    typer.echo(f"  {'level':<8}  " + "  ".join(f"{m:>15}" for m in _LEVEL_METRICS))
    for level in levels:
        cells = "  ".join(f"{_fmt(values.get(('strategy', level, m))):>15}" for m in _LEVEL_METRICS)
        typer.echo(f"  {_bps(level):<8}  {cells}")
    typer.echo(
        f"gap max: count share {_fmt(result.get('gap_max_count_share'))}, "
        f"size share {_fmt(result.get('gap_max_size_share'))}"
    )
    typer.echo(
        f"dsr {_fmt(result.get('dsr'))}, dsr excess SPY {_fmt(result.get('dsr_excess'))} "
        f"(basis {result.get('dsr_basis')}, n trials {result.get('n_trials')})"
    )
    typer.echo(
        f"flags: red flag {_fmt(result.get('red_flag'))}, synthetic "
        f"{_fmt(trial.get('synthetic'))}, holdout repeat {_fmt(trial.get('holdout_repeat'))}"
    )
    for label, key in (
        ("holdout reason", "holdout_reason"),
        ("gap override", "gap_override_reason"),
    ):
        if trial.get(key):
            typer.echo(f"{label}: {_scrubbed(str(trial[key]), settings)}")


# --- Strategy lab: sweep, lab status (strategy-lab plan T111) -----------------------

#: What every lab command says on a store without the lab tables (plan choice 2).
LAB_MIGRATION_HINT = (
    "lab not initialised: run the lab migration first; until then this store keeps "
    "the Phase 3 rules (backtest, hypothesis register)"
)
#: Errors a lab command reports as a refusal (exit 2): raised before anything is
#: written, or inside a write chunk that rolls back. `LabNotInitialised` is separate.
_LAB_REFUSALS = (registry.RegistryError, ValueError)
#: `run_sweep`'s refusals, each raised before it writes a row (its docstring); the
#: unknown slug and the budget are checked by `sweep run` itself first. Any other
#: error comes after the run opened, so it exits 1, not as a refusal.
_SWEEP_RUN_REFUSALS = (
    lab.RegistryTooLarge,
    lab.NoCodeVintage,
    lab_queries.SweepNotCompleteError,
    registry.UnmarkedStoreRefused,
    lab_sweep.DefaultWindowOverlapError,
)


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _describe_failure(exc: BaseException, *, scheduled: bool = False) -> str:
    """`_describe` plus the plain next step (#2203); display only."""
    return f"{_describe(exc)}\n{plain.failure_hint(exc, scheduled=scheduled)}"


def _crash_scrubbed(text: str, secrets: Sequence[str]) -> str:
    """`text`, a crash's failure line or traceback, through the `cli_record` scrub and
    the wider masking a crash needs.

    A traceback prints `repr()` text and every chained cause, so on top of the
    `cli_record` scrub each of `secrets` is also masked in any case and in its
    repr-escaped form, as the Alerter does for a delivery error, and in its
    JSON-escaped and bytes-repr forms (#3697): a request body or a raw payload in an
    error prints the secret that way. With no `secrets` only the scrub's patterns
    apply (emails, key-shaped tokens, credential header lines)."""
    text = scrub_text(text, secrets=secrets)[0]
    forms = {
        form
        for secret in secrets
        for form in (
            secret,
            repr(secret)[1:-1],
            json.dumps(secret)[1:-1],
            repr(secret.encode())[2:-1],
        )
        if form
    }
    for form in sorted(forms, key=len, reverse=True):
        text = re.sub(re.escape(form), SCRUBBED, text, flags=re.IGNORECASE)
    return text


def _echo_traceback(exc: BaseException, settings: Settings) -> None:
    """Print the scrubbed traceback of a crash to stderr, after its failure line
    (#3621): the frames, the chain of causes and contexts, and any notes; source
    lines of code, never locals. Crash sites only; a refusal prints no traceback.
    Masked as `_crash_scrubbed` describes."""
    text = "".join(traceback.format_exception(exc))
    typer.echo(_crash_scrubbed(text, _configured_secrets(settings)), err=True)


def _echo_escaped(exc: Exception) -> None:
    """Print the failure line and the scrubbed traceback of an exception no command
    caught (#3697) to stderr, in place of Python's default handler, which scrubs
    nothing; a scheduled job's stderr is a log file.

    Settings are loaded here for their secrets. They may be what failed to load, so
    when they cannot be built the pattern-only scrub is used: no configured secret is
    known then, and the config models keep input values out of their own errors."""
    try:
        secrets = _configured_secrets(get_settings())
    except Exception:
        secrets = []
    typer.echo(_crash_scrubbed(f"failed: {_describe(exc)}", secrets), err=True)
    typer.echo(_crash_scrubbed("".join(traceback.format_exception(exc)), secrets), err=True)


def _echo_scrubbed(text: str, settings: Settings) -> None:
    """Print `text` through the `cli_record` fixture scrub (every lab command's output)."""
    typer.echo(_scrubbed(text, settings))


def _lab_fail(exc: BaseException, settings: Settings) -> typer.Exit:
    """Exit 2: the migration hint for `LabNotInitialised` (or a store with no
    registry at all), else the scrubbed refusal."""
    if isinstance(exc, (LabNotInitialised, schema.RegistryNotInitialised)):
        return _fail(LAB_MIGRATION_HINT, USAGE_ERROR)
    return _fail(_scrubbed(f"refused: {type(exc).__name__}: {exc}", settings), USAGE_ERROR)


def _hypothesis_slug(conn: duckdb.DuckDBPyConnection, hypothesis_id: int) -> str:
    return registry.get_hypothesis_by_id(conn, hypothesis_id).slug


def _sweep_state_lines(
    conn: duckdb.DuckDBPyConnection, sweep: lab_registry.SweepRecord
) -> list[str]:
    """One sweep's state and the slugs of its stale, terminal-failed and unrun variants."""
    state = lab_queries.sweep_state(conn, sweep.sweep_id)
    lines = [
        f"sweep {sweep.slug} (registration {sweep.sweep_id}, {sweep.family}): "
        f"{sweep.n_variants} variants; {state.state}"
    ]
    for label, variants in (
        ("stale", state.stale),
        ("terminal-failed", state.terminal_failed),
        ("unrun", state.unrun),
    ):
        slugs = [_hypothesis_slug(conn, v.hypothesis_id) for v in variants]
        lines.append(f"  {label}: {', '.join(slugs) or 'none'}")
    return lines


def _sweep_status_text(conn: duckdb.DuckDBPyConnection, slug: str | None) -> str:
    """`sweep status [<slug>]`: one sweep, or every slug's latest registration."""
    lab_schema.require_lab(conn)
    if slug is not None:
        record = lab_registry.sweep_by_slug(conn, slug)
        if record is None:
            raise ValueError(f"no sweep is registered as {slug!r}")
        return "\n".join(_sweep_state_lines(conn, record))
    slugs = [
        str(s) for (s,) in conn.execute("SELECT DISTINCT slug FROM sweeps ORDER BY 1").fetchall()
    ]
    lines: list[str] = []
    for each in slugs:
        record = lab_registry.sweep_by_slug(conn, each)
        assert record is not None
        lines.extend(_sweep_state_lines(conn, record))
    return "\n".join(lines) if lines else "no sweeps registered"


def _sweep_run_text(outcome: lab.SweepRunOutcome, conn: duckdb.DuckDBPyConnection) -> str:
    """`sweep run`'s summary: the run's counts, then one line per trial it opened."""
    lines = [
        f"sweep run {outcome.sweep_run_id} (registration {outcome.sweep_id}"
        f"{', rerun' if outcome.rerun else ''}): {outcome.n_declared} declared, "
        f"{outcome.n_planned} planned, {outcome.n_ok} ok, {outcome.n_failed} failed, "
        f"{outcome.n_terminal_failed} terminal-failed; "
        f"{'complete' if outcome.completed else 'incomplete'}"
        f"{'; stopped by the time budget' if outcome.stopped_by_budget else ''}; "
        f"{outcome.seconds:.1f} s"
    ]
    lines += [f"warning: {w}" for w in outcome.warnings]
    for t in outcome.trials:
        lines.append(
            f"  trial {t.trial_id}: {_hypothesis_slug(conn, t.hypothesis_id)} "
            f"(group {t.read_group_index}) {t.status}" + (f": {t.message}" if t.message else "")
        )
    return "\n".join(lines)


# --- Research registry: experiment, experiments, dataset (plan T83) ----------------

#: Export formats `dataset register` counts rows of (spec req 11: "where tabular").
_TABULAR_SUFFIXES = frozenset({".csv", ".tsv", ".parquet"})
#: Errors a research command reports as a refusal (exit 2): nothing was written.
_RESEARCH_REFUSALS = (ExperimentFileError, registry.RegistryError, ValueError)
#: `dataset register` also refuses an export or split file it cannot read or parse.
_DATASET_REFUSALS = (*_RESEARCH_REFUSALS, OSError, pl.exceptions.PolarsError)


def _experiments_dir(settings: Settings) -> Path:
    """`research.experiments_dir`, relative to the project root unless absolute."""
    configured = Path(settings.research.experiments_dir)
    return configured if configured.is_absolute() else PROJECT_ROOT / configured


def _refusal(exc: BaseException, settings: Settings) -> typer.Exit:
    return _fail(_scrubbed(f"refused: {exc}", settings), USAGE_ERROR)


def _parse_aware(flag: str, value: str, settings: Callable[[], Settings]) -> datetime:
    """An ISO datetime that carries its UTC offset, returned in UTC; a naive one is a
    usage error (exit 2) before anything is written."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _input_fail(f"{flag} {value!r} is not an ISO datetime", settings) from None
    if parsed.tzinfo is None:
        raise _input_fail(
            f"{flag} {value!r} has no UTC offset; give one, e.g. 2026-10-31T20:00:00+00:00",
            settings,
        )
    return parsed.astimezone(UTC)


def _exposure_pins(values: Sequence[str], settings: Callable[[], Settings]) -> dict[str, str]:
    """`--pin name=value` pairs; one without an `=` or a name is a usage error."""
    pins: dict[str, str] = {}
    for item in values:
        name, sep, value = item.partition("=")
        if not sep or not name.strip():
            raise _input_fail(f"--pin {item!r} must be <name>=<value>", settings)
        pins[name.strip()] = value
    return pins


def _exposure_line(r: research.ExposureRecord) -> str:
    """One `exposures` row. Only a `store` record over a holdout is a spend; an
    `open_data` one over it only overlaps and spends nothing (amendment, question 2)."""
    if not r.overlaps_holdout:
        holdout = "-"
    else:
        holdout = "spends-holdout" if r.source == "store" else "overlaps-holdout"
    return (
        f"{r.exposure_id}  {r.candidate_ref}  {r.source}  {_fmt(r.family)}  "
        f"{r.read_at.isoformat()}  {r.window_start}..{r.window_end}  "
        f"{r.n_configurations}  {r.verdict}  {holdout}  "
        f"{'verified' if r.probe_verified else 'unverified'}  "
        f"{'synthetic' if r.synthetic else 'real'}"
    )


def _read_config(path: Path, settings: Settings) -> dict[str, Any]:
    """`--config`'s JSON object, refused (exit 2) before anything is written."""
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        message = f"--config {path}: not a readable JSON file ({exc})"
        raise _fail(_scrubbed(message, settings), USAGE_ERROR) from None
    if not isinstance(config, dict):
        raise _fail(_scrubbed(f"--config {path}: must be a JSON object", settings), USAGE_ERROR)
    return config


def _sealed_periods(
    extra: Sequence[str], settings: Callable[[], Settings]
) -> list[tuple[date, date]]:
    """The `--sealed-period <start> <end>` pairs from the command's extra
    arguments (Typer cannot declare a repeated two-value option). Any other
    extra argument, such as an unknown flag, is a usage error."""
    periods: list[tuple[date, date]] = []
    rest = list(extra)
    while rest:
        flag = rest.pop(0)
        if flag != "--sealed-period":
            raise _input_fail(f"no such option or argument: {flag}", settings)
        if len(rest) < 2 or any(v.startswith("--") for v in rest[:2]):
            raise _fail("--sealed-period takes two dates, <start> <end>", USAGE_ERROR)
        start = _parse_day("--sealed-period", rest.pop(0), settings)
        end = _parse_day("--sealed-period", rest.pop(0), settings)
        assert start is not None and end is not None
        if end < start:
            raise _fail(f"--sealed-period end {end} is before its start {start}", USAGE_ERROR)
        periods.append((start, end))
    return periods


def _study_table(record: research.RegistrationRecord) -> dict[str, Any] | None:
    """The registration's frozen `[study]` table, from its hashed `params_json`."""
    study = json.loads(record.params_json).get("study")
    return study if isinstance(study, dict) else None


def _study_configurations(slug: str, study: Mapping[str, Any]) -> int:
    """`study.configurations`, refused (ValueError) when absent or not a positive int."""
    value = study.get("configurations")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{slug}: study.configurations is missing or not a positive integer")
    return value


def _declared_configurations(record: research.RegistrationRecord, given: int | None) -> int:
    """`experiment open`'s configurations: a `[study]` registration's
    `study.configurations`, refusing a different value (#2440); else `given` or 1."""
    study = _study_table(record)
    if study is None:
        return 1 if given is None else given
    declared = _study_configurations(record.slug, study)
    if given is not None and given != declared:
        raise ValueError(
            f"--configurations {given} differs from {record.slug}'s study.configurations "
            f"{declared}; the file declares the run's configurations"
        )
    return declared


def _close_study_failed(settings: Settings, handle: RunHandle, message: str) -> str:
    """Close `handle`'s run `failed` with `message`; returns the line saying what happened."""
    try:
        with open_for_write(settings) as conn:
            research.close_run(conn, handle, "failed", message)
    except research.RunAlreadyClosed:
        return f"run {handle.run_id}: already has its result row"
    except Exception as exc:  # the run stays unfinished: say so, never hide it
        return (
            f"run {handle.run_id}: could not be closed ({type(exc).__name__}: {exc}); it is "
            "unfinished, close it with `experiment abandon`"
        )
    return f"run {handle.run_id}: failed ({handle.slug})"


def _study_scrubbed(text: str, settings: Settings) -> str:
    """Scrub secrets and local paths from study result and failure text."""
    text = _scrubbed(text, settings)
    paths = {
        str(Path.home()),
        str(settings.store.path),
        str(Path(settings.store.path).resolve()),
    }
    for path in sorted(paths, key=len, reverse=True):
        if path not in {"", ".", "/"}:
            text = text.replace(path, "<path>")
    return text


def _experiment_study(settings: Settings, run_id: int, *, real: Settings | None = None) -> None:
    """`experiment study --run <id>` (amendment 2026-10-28 #2440, plan T304).

    Refusals (exit 2) write nothing; after them any exception closes the run
    `failed` with its scrubbed message (exit 1). `real` is the settings whose
    store is the real one for `attach_run`'s synthetic rule. The command passes
    none, so its configured store is the real store and only a non-synthetic
    run attaches; a test passes the original's settings to study a synthetic
    run on a temp-file copy, which every count excludes.
    """
    if (missing := _store_missing(settings)) is not None:
        raise missing
    real_store = real if real is not None else settings
    try:
        with open_for_write(settings) as conn:
            schema.init_schema(conn)
            handle = research.attach_run(conn, run_id, settings=real_store)
            record = research.get_registration(conn, handle.slug)
    except StoreLockedError as exc:
        raise _fail(_scrubbed(f"store busy: {exc}", settings), ExitCode.FAILED) from None
    except _RESEARCH_REFUSALS as exc:
        raise _refusal(exc, settings) from None
    if handle.database != str(Path(settings.store.path).resolve()):
        raise _refusal(ValueError(f"run {run_id} was opened on another store"), settings)
    if record.registration_id != handle.registration_id:
        raise _refusal(
            ValueError(
                f"run {run_id} is under registration {handle.registration_id}, superseded by "
                f"{record.registration_id}; abandon it"
            ),
            settings,
        )
    design = _study_table(record)
    if design is None:
        raise _refusal(ValueError(f"run {run_id}: {record.slug} has no [study] table"), settings)
    try:
        n_configurations = _study_configurations(record.slug, design)
        for line in design.get("kill", ()):  # #3704: the one t; refuse before the run is spent
            if line.get("t", "min") != "min":
                raise ValueError(f'{record.slug}: kill line {line.get("name")!r} t must be "min"')
        # Knowable from the frozen dates: refuse before `load_dataset` reads anything (#3679).
        if design.get("se_method") == "quarter_cluster_t":
            thin = thin_window_reason(
                record.window_start,
                record.window_end,
                [line.get("entry_start") for line in design.get("kill", ())],
            )
            if thin is not None:
                raise ValueError(f"{record.slug}: {thin}")
    except ValueError as exc:
        raise _refusal(exc, settings) from None
    study = SimpleNamespace(
        slug=record.slug,
        study=design,
        window_start=record.window_start,
        window_end=record.window_end,
    )
    try:
        result = run_study(handle, study, load_dataset(handle), settings=settings)
        primary = result.primary
        with open_for_write(settings) as conn:
            outcome = research.write_result(
                conn,
                handle,
                primary_value=float(primary["value"]),
                primary_ci_low=float(primary["ci_low"]),
                primary_ci_high=float(primary["ci_high"]),
                n_observations=int(primary["n"]),
                n_clusters=int(primary["n_clusters"]),
                n_configurations=n_configurations,
                artifact_sha256=result.artifact_sha256,
                artifact_path=str(result.artifact_path),
                secondary=result.secondary,
                exploratory=result.exploratory,
            )
    except BaseException as exc:  # any exception closes the run failed (#2440)
        message = _study_scrubbed(f"{type(exc).__name__}: {exc}", settings)
        _echo_scrubbed(
            _study_scrubbed(
                run_with_sigint_ignored(lambda: _close_study_failed(settings, handle, message)),
                settings,
            ),
            settings,
        )
        _echo_scrubbed(f"  {message}", settings)
        raise typer.Exit(
            INTERRUPTED_EXIT if isinstance(exc, KeyboardInterrupt) else ExitCode.FAILED
        ) from None
    kills = ", ".join(
        f"{name} {'killed' if line['killed'] else 'holds'}"
        for name, line in result.summary["kill"].items()
    )
    _echo_scrubbed(
        "\n".join(
            (
                f"run {run_id}: {outcome} ({handle.slug}, {n_configurations} configurations)",
                f"  primary {_fmt(primary['value'])} bp [{_fmt(primary['ci_low'])}, "
                f"{_fmt(primary['ci_high'])}] over {primary['n']} events, "
                f"{primary['n_clusters']} clusters",
                f"  kill lines: {kills or 'none'}",
                f"  artifact {result.artifact_path} sha256 {result.artifact_sha256}",
            )
        ),
        settings,
    )
    if outcome != "ok":
        raise typer.Exit(ExitCode.FAILED)


def _flag_names(run: research.RunSummary) -> str:
    flags = [
        name
        for name, on in (
            ("synthetic", run.synthetic),
            ("spent", run.holdout_spent),
            ("repeat", run.holdout_repeat),
        )
        if on
    ]
    return ",".join(flags) or "-"


# --- Research labeling: corpus, frame, gold, label, review (plan T124) -------------

#: The frame's registered dataset name (C7; `research.labeling.frame.register`).
FRAME_DATASET = "departure-reason-frame"
#: The gold sample's size when `--n` is not given (req 10, owner decision 3).
GOLD_N_DEFAULT = 150
#: The exit code of a command the owner stopped with Ctrl-C (128 + SIGINT).
INTERRUPTED_EXIT = ExitCode.INTERRUPTED
#: Errors a labeling command reports as a refusal (exit 2): the research refusals,
#: an export it cannot read, a changed export, a records file the spend sum refuses,
#: and another labeling run holding the research store's run lock.
_LABELING_REFUSALS = (
    *_DATASET_REFUSALS,
    DatasetChanged,
    job.RunInProgress,
    job.UnexpectedInferenceFile,
)


def _export_path(settings: Settings, record: research.DatasetRecord) -> Path:
    """Where the research store keeps a frame or gold export, by its content address
    (spec "Research store layout"): the caller checks the file against the row's
    SHA-256, and a dataset row's own `path` is read only by `research.load_dataset`."""
    if record.name == FRAME_DATASET:
        return datafiles.frame_path(settings, record.sha256)
    if record.name == gold.DATASET_NAME:
        return datafiles.gold_path(settings, record.sha256)
    raise ExperimentFileError(
        f"dataset {record.dataset_id} is {record.name!r}: neither "
        f"{FRAME_DATASET} nor {gold.DATASET_NAME}"
    )


def _latest_run_id(conn: duckdb.DuckDBPyConnection) -> int:
    """The newest research run id (0 when none), to tell a refusal before any run
    opened from a failure after one did."""
    return max((r.run_id for r in research.list_runs(conn, include_synthetic=True)), default=0)


def _fresh_transaction(conn: duckdb.DuckDBPyConnection) -> None:
    """Roll back whatever transaction is open (none is fine) and begin a new one, so
    `open_for_write`'s rollback on the way out has one to end and the error that got
    us here is the one raised (#1351). `begin` is not a probe: inside an open
    transaction it fails and aborts that transaction."""
    try:
        conn.rollback()
    except duckdb.TransactionException:
        conn.begin()  # no transaction was open to roll back
    else:
        conn.begin()


def _close_open_runs(
    conn: duckdb.DuckDBPyConnection, settings: Settings, after: int, why: str
) -> list[int]:
    """The run ids above `after` (the ones this command opened), each still-open one
    closed `failed` with `why`; the caller commits them."""
    runs = [r for r in research.list_runs(conn, include_synthetic=True) if r.run_id > after]
    for run in runs:
        if run.outcome == research.UNFINISHED:
            handle = research.attach_run(conn, run.run_id, settings=settings)
            research.close_run(conn, handle, "failed", _scrubbed(f"interrupted: {why}", settings))
    return sorted(r.run_id for r in runs)


def _page_argv(session: Path, *page_args: str) -> list[str]:
    """`streamlit run` on the review page, bound to localhost with usage stats off
    (ADR 0011 point 3), the page's own arguments after `--` (C10, #1330)."""
    return [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(REVIEW_PAGE),
        "--server.address",
        "localhost",
        "--browser.gatherUsageStats",
        "false",
        *_LOOPBACK_HOST_FLAGS,
        "--client.showErrorDetails",
        "none",
        "--",
        "--session",
        str(session),
        *page_args,
    ]


def _launch(launcher: Launcher, argv: list[str]) -> int:
    """Run the page and return its exit status; Ctrl-C ends it like any other exit
    (#1330 point 3: the command then checks the session either way)."""
    try:
        return launcher(argv)
    except KeyboardInterrupt:
        return INTERRUPTED_EXIT


def _code_version_text() -> str:
    """`<commit>` or `<commit>+dirty` from `store.registry.code_version` (#1330 point 4)."""
    commit, dirty = registry.code_version()
    return f"{commit}+dirty" if dirty else commit


def _parse_as_of(value: str, settings: Callable[[], Settings]) -> datetime:
    """`--as-of`: an ISO datetime carrying its UTC offset, returned in UTC."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _input_fail(f"--as-of {value!r} is not an ISO datetime", settings) from None
    if parsed.tzinfo is None:
        raise _input_fail(
            f"--as-of {value!r} has no UTC offset; give one, e.g. 2026-10-09T00:00:00+00:00",
            settings,
        )
    return parsed.astimezone(UTC)


def _gold_open_count(session: gold.GoldSession) -> int:
    """Cases with no final answer (open or skipped): a partial session is never locked."""
    status, _, _ = gold._states(session)
    return sum(1 for s in status.values() if s in ("open", "skipped"))


#: The pilot experiment file whose `primary.min_clusters` is the gold lock's floor (#1492).
GOLD_PILOT_FILE = "departure-reason-pilot.md"


def _gold_floor(settings: Settings) -> int:
    """The text-based floor: `primary.min_clusters` of the pilot experiment file in
    `research.experiments_dir`, parsed by the experiment parser (one copy, #1492)."""
    directory = _experiments_dir(settings)
    path = directory / GOLD_PILOT_FILE
    if not path.is_file():
        raise ExperimentFileError(f"no pilot experiment file at {path}; the floor comes from it")
    return parse_experiment_file(path, directory, settings=settings).primary_min_clusters


def _echo_basis_counts(counts: gold.BasisCounts, floor: int) -> None:
    """The pre-lock summary (#1492 item 4): the five counts over the random draw's
    `pilot` cases, the text-based scorable count against the floor, and per round."""

    def five(c: gold.RoundCounts) -> str:
        return ", ".join(f"{k} {c.counts[k]}" for k in gold.BASIS_COUNT_KEYS)

    typer.echo(f"gold basis counts (pilot, random draw, {counts.n_pilot} cases): {five(counts)}")
    for draw_round, c in counts.by_round.items():
        typer.echo(f"  round {draw_round} ({c.n_pilot} cases): {five(c)}")
    typer.echo(
        f"text-based scorable pilot count {counts.scorable_pilot_text} (floor {floor}); "
        f"scorable pilot count {counts.scorable_pilot}"
    )


def _settle_gold(session: gold.GoldSession, settings: Settings, *, recovery: bool) -> None:
    """After the page (or for `--lock`): on a complete session print the basis
    counts; at or above the floor lock it on an `open_for_write` connection and print
    the scorable `pilot` counts and the export's hash; under the floor print the
    floor and the suggested `n` and leave it unlocked (exit 0, #1492 item 4); a
    partial one prints its open count and stays unlocked (#1330 point 3)."""
    open_count = _gold_open_count(session)
    if open_count:
        message = (
            f"gold session: {open_count} of {len(session.cases)} cases open; "
            "left unlocked (run `tradepartner research gold` to resume)"
        )
        if recovery:
            raise _fail(f"refused: {message}", USAGE_ERROR)
        typer.echo(message)
        return
    if session.lock_path.exists():  # already locked: print its lock, no floor check
        _echo_locked(gold.lock_gold(session, lambda: open_for_write(settings), text_floor=0))
        return
    floor = _gold_floor(settings)
    counts = gold.basis_counts(session)
    _echo_basis_counts(counts, floor)
    if counts.scorable_pilot_text < floor:
        suggested = gold.suggested_n(session, counts, floor)
        typer.echo(
            f"gold session: the text-based scorable pilot count is under the floor {floor}; "
            "left unlocked"
        )
        if suggested is None:
            typer.echo("  no text-based items: no extension suggested")
        else:
            typer.echo(
                f"  suggested n {suggested}: `tradepartner research gold --extend {suggested}`"
            )
        return
    result = gold.lock_gold(session, lambda: open_for_write(settings), text_floor=floor)
    if result.state == "busy":
        raise _fail(_scrubbed(result.message or "store busy", settings), ExitCode.FAILED)
    _echo_locked(result)


def _echo_locked(result: gold.LockResult) -> None:
    typer.echo(
        f"gold session locked: dataset {result.dataset_id}, scorable pilot count "
        f"{result.scorable_pilot}, text-based {result.scorable_pilot_text}, "
        f"sha256 {result.sha256}"
    )


def _review_open_count(session: review.ReviewSession) -> int:
    """Items with no final decision: a partial session is never finished."""
    return sum(1 for line in review.final_lines(session).values() if line is None)


def _settle_review(session: review.ReviewSession, settings: Settings, *, recovery: bool) -> None:
    """After the page (or for `--finish`): finish a fully decided session on an
    `open_for_write` connection and print `n_reviewed` and the review file's hash; a
    partial one prints its open count and stays unfinished (#1330 point 3)."""
    open_count = _review_open_count(session)
    if open_count:
        message = (
            f"review session: {open_count} of {len(session.items)} items open; "
            f"left unfinished (run `tradepartner research review --run {session.run_id}` "
            "to resume)"
        )
        if recovery:
            raise _fail(f"refused: {message}", USAGE_ERROR)
        typer.echo(message)
        return
    writable = dataclasses.replace(session, connect=lambda: open_for_write(settings))
    try:
        result = review.finish(writable)
    except StoreLockedError as exc:
        raise _fail(_scrubbed(f"store busy: {exc}", settings), ExitCode.FAILED) from None
    typer.echo(
        f"review finished: run {session.run_id} {result.outcome}, n_reviewed "
        f"{result.metrics['n_reviewed']}, dataset {result.dataset_id}, sha256 {result.sha256}"
    )


# --- Phase 4: the paper commands (plan T67) ---------------------------------------

#: `build_broker`'s shape: the settings, the command's one clock and the book,
#: whose own paper key pair the broker reads (ADR 0017 B.2, plan T155b).
BrokerFactory = Callable[[Settings, Clock, str], Broker]


#: The `paper` commands' refusal exit codes besides `paper run`'s (module docstring).
PAPER_REFUSAL_EXIT: Mapping[str, ExitCode] = MappingProxyType(
    {"refused": ExitCode.REFUSED, "locked": ExitCode.LOCKED, "no_window": ExitCode.NO_WINDOW}
)


#: `--reason`, required by `stop`, `kill`, `resume`, `abandon`, `override` and `settle`.
_REASON_OPTION = typer.Option("--reason", help="why, in words (journaled)")
#: `--book`, on every `paper` command but `shakedown` (ADR
#: 0017 B.2 and B.7; plans T155b and T156).
_BOOK_OPTION = typer.Option(
    "--book", help="the book token (default paper.book_id)", allow_from_autoenv=False
)


def _checked_book(book: str | None, settings: Callable[[], Settings]) -> str | None:
    """`--book`'s value after the token grammar (`journal.check_book_id`); a usage
    error (2) outside it, before any store is opened."""
    if book is not None:
        try:
            journal.check_book_id(book)
        except ValueError as exc:
            raise _input_fail(f"--book: {exc}", settings) from exc
    return book


def _run_lines(prefix: str, outcome: paper_run.RunOutcome, settings: Settings) -> None:
    """`paper run`'s line for one run's outcome and its notes, scrubbed."""
    _echo_scrubbed(
        f"{prefix}: {outcome.status} (run {_fmt(outcome.run_id)}, session "
        f"{_fmt(outcome.session)}, kind {_fmt(outcome.kind)})",
        settings,
    )
    for note in outcome.notes:
        _echo_scrubbed(f"  {note}", settings)


def replace_wait(s: Settings, seconds: int) -> Settings:
    """`s` with `store.lock_retry_seconds` set to `seconds`."""
    store = s.store.model_copy(update={"lock_retry_seconds": seconds})
    return s.model_copy(update={"store": store})


def _writer_settings(s: Settings) -> Settings:
    """`s` with the longer `store.writer_lock_retry_seconds` as the lock wait: the
    scheduled writers (`paper run`, `paper kill`, `ingest`) out-wait a long reader (#2178)."""
    return replace_wait(s, s.store.writer_lock_retry_seconds)


_HOLDER_RE = re.compile(r"held in (.+?)\s*\(PID (\d+)\)")
# `switch.engage` folds its error into `WriteFailed` as `"<class name>: <message>"`.
_STORE_LOCKED_RE = re.compile(r"\bStore(?:SameProcess)?LockedError: ")


def _lock_holder(exc: BaseException | str) -> str:
    """Who holds the store, as far as the lock error (or its message) says:
    DuckDB's process and PID, else a plain "an unidentified process"."""
    found = _HOLDER_RE.search(str(exc))
    if found is not None:
        return f"{Path(found.group(1)).name}, pid {found.group(2)}"
    if "already open in this process" in str(exc):
        return "another connection in this process"
    return "an unidentified process"


def _cost_lines(
    book_id: str, window_id: int, cutoff: datetime, cost: paper_slippage.MeasuredCost
) -> list[str]:
    """`paper cost`'s output: buys, sells, pooled, the counts and the figure to freeze."""

    def part(name: str, group: paper_slippage.SideSlippage) -> str:
        if group.wmean_bp is None:
            return f"{name} n=0"
        return f"{name} n={group.count} {group.wmean_bp:+.1f}"

    pool = cost.slippage
    stop = "no stop" if cost.stop_session is None else f"stop session {cost.stop_session}"
    figure = (
        "no order measured, nothing to freeze"
        if cost.figure_bp is None
        else f"{cost.figure_bp:.0f} bp per side (pooled, rounded to 5 bp)"
    )
    return [
        f"paper cost: book {book_id}, window {window_id}, as of {_et(cutoff)}; per order "
        "against the session's bar open, weighted by filled notional (bp, positive = paid "
        "more)",
        f"  {part('buys', pool.buy)}; {part('sells', pool.sell)}; {part('pooled', pool.overall)}",
        f"  left out: {cost.stop_run} orders of stop runs, {cost.after_stop} on or after "
        f"the stop ({stop})",
        f"  split at arrival (open->arrival + arrival->fill = total, orders with an "
        f"arrival price): {paper_slippage.split_part('buys', pool.buy_split)}; "
        f"{paper_slippage.split_part('sells', pool.sell_split)}; "
        f"{paper_slippage.split_part('pooled', pool.overall_split)}; "
        f"no arrival price {pool.no_arrival}",
        f"  counted apart: no bar {pool.no_bar}, off session {pool.off_session}, "
        f"pending {pool.pending}",
        f"  {part('on sessions a month-end book also traded (in the pool)', cost.month_end)}",
        f"  figure to freeze: {figure}",
    ]


def _paper_call[T](settings: Settings, call: Callable[[], T]) -> T:
    """`call()`, every refusal and failure turned into its scrubbed message and exit."""
    code: ExitCode | LotsReconcileExit
    try:
        return call()
    except (LockHeld, StoreLockedError) as exc:
        message, code = f"refused: locked: {exc}", PAPER_REFUSAL_EXIT["locked"]
    except reconcile_run.NoWindowError as exc:  # its message starts `no_window:`
        message, code = f"refused: {exc}", PAPER_REFUSAL_EXIT["no_window"]
    except window.WindowCommandRefused as exc:
        key = "no_window" if exc.reason == window.NO_WINDOW else "refused"
        message, code = f"refused: {exc.reason}: {exc}", PAPER_REFUSAL_EXIT[key]
    except window.StartRefusedError as exc:
        message, code = f"refused: {exc.reason}: {exc}", PAPER_REFUSAL_EXIT["refused"]
    except registry.UnknownHypothesis as exc:
        message, code = f"refused: unknown_hypothesis: {exc}", PAPER_REFUSAL_EXIT["refused"]
    except (schema.SchemaVersionError, store_backup_module.BackupError) as exc:
        message, code = f"refused: {exc}", PAPER_REFUSAL_EXIT["refused"]
    except window.KillWriteFailed as exc:
        message, code = f"failed: {exc}", ExitCode.WRITE_FAILED
    except Exception as exc:
        failure = _fail(_scrubbed(f"failed: {_describe_failure(exc)}", settings), ExitCode.FAILED)
        _echo_traceback(exc, settings)
        raise failure from exc
    raise _fail(_scrubbed(message, settings), code)


#: The scheduled paper run's time, as the scheduling runbook sets it (08:05 ET), said
#: to the owner where fills wait for it (#2201). Display text only; nothing reads it.
PAPER_RUN_TIME_TEXT = "08:05 ET"
_FILLS_NOTE = (
    "Orders were sent; fills or rejections are recorded at the next scheduled run "
    f"({PAPER_RUN_TIME_TEXT})"
)


def _et(value: Any) -> str:
    """An owner-facing time: Eastern first, UTC beside it for the audit trail (#2201).
    A date or a non-time value goes through `_fmt` unchanged."""
    if isinstance(value, datetime) and value.tzinfo is not None:
        eastern = value.astimezone(_NEW_YORK)
        utc = value.astimezone(UTC)
        return f"{eastern:%Y-%m-%d %H:%M} ET ({utc:%H:%M} UTC)"
    return _fmt(value)


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _book_first_lines(
    summaries: Sequence[ops.BookSummary],
    items: Sequence[waiting.WaitingItem],
    now: datetime,
    overdue: Sequence[ops.OverdueDelisting] = (),
) -> list[str]:
    """One plain sentence per book, before any counts (#2201): `daily: trading, 0
    issues`, or `main: halted 2 days, run: <resume command>`. Each overdue delisting
    cash item counts as an issue, so this line is never calmer than the ones below."""
    lines = []
    for row in summaries:
        mine = [item for item in items if item.book_id == row.book_id]
        late = sum(1 for item in overdue if item.book_id == row.book_id)
        halt = next((i for i in mine if i.kind == "kill_switch_engaged"), None)
        if halt is not None or row.switch_state.engaged:
            others = len(mine) + late - (1 if halt is not None else 0)
            if halt is None or not isinstance(halt.since, datetime):
                age = "halted"
            else:
                days = (
                    now.astimezone(_NEW_YORK).date() - halt.since.astimezone(_NEW_YORK).date()
                ).days
                age = "halted today" if days <= 0 else f"halted {_plural(days, 'day')}"
            more = f", {_plural(others, 'other issue')}" if others else ""
            fix = f"; run: {halt.command}" if halt is not None and halt.command else ""
            lines.append(f"{row.book_id}: {age}{more}{fix}")
            continue
        if not row.is_open:
            state = "window closed"
        elif row.switch_state.run_in_progress:
            state = "run in progress"
        elif row.restricted:
            # #2266 item 12: a book with only breaks trades every other name
            state = f"trading, restricted in {', '.join(row.restricted)} (not halted)"
        else:
            state = "trading"
        lines.append(f"{row.book_id}: {state}, {_plural(len(mine) + late, 'issue')}")
    return lines


def _summary_lines(summaries: Sequence[ops.BookSummary], now: datetime) -> list[str]:
    """`paper status --all`: the operations page's one-row-per-book summary (spec
    req 12 as amended 2026-10-09), one line per book in token order."""
    if not summaries:
        return ["paper status: no paper window yet"]
    lines = []
    for row in summaries:
        state = row.switch_state
        switch_text = (
            "engaged"
            if state.engaged
            else ("run in progress" if state.run_in_progress else "released")
        )
        traded = ops.rebalance_traded_today(row, now=now)
        line = (
            f"book {row.book_id}: window {row.window.window_id} "
            f"{'open' if row.is_open else 'closed'}; positions {row.positions_count}; "
            f"open orders {row.open_orders_count}; kill switch {switch_text}; "
            f"last run {_fmt(row.last_run_status)}; "
            f"next rebalance {_fmt(row.next_rebalance_session)}"
            + ("" if row.next_rebalance_session is None else " (data day; trades the next session)")
        )
        if row.open_breaks:
            line += f"; open breaks {row.open_breaks}" + (
                f" (restricted: {', '.join(row.restricted)})" if row.restricted else ""
            )
        if traded is not None:
            result = "traded today" if row.last_run_has_orders else "ran today with no orders"
            line += f"; rebalance {traded} {result}"
        if row.open_orders_count and row.last_run_kind == "rebalance":
            line += f"; {_FILLS_NOTE}"
        if message := paper_message.owner_message(row.last_run_message):
            line += f"; {message}"
        lines.append(line)
    return lines


def _overdue_delisting_lines(items: Sequence[ops.OverdueDelisting]) -> list[str]:
    """One line per book's overdue delisting cash after `paper status --all`'s rows (#411)."""
    return [f"book {item.book_id}; {item.line}" for item in items]


def _edgar_age_lines(age: ops.EdgarAge | None) -> list[str]:
    """`paper status --all`'s EDGAR data age line, when it is over its limit (#2197)."""
    return [] if age is None else [age.line]


def _waiting_lines(items: Sequence[waiting.WaitingItem]) -> list[str]:
    """Format the owner queue after all `paper status --all` book lines."""
    if not items:
        return ["waiting on you: nothing"]
    lines = [f"waiting on you ({len(items)}):"]
    for item in items:
        since = _et(item.since)
        lines.append(
            f"  book {item.book_id}; {item.kind}: {item.detail}; "
            f"since {since}; command {item.command or '-'}"
        )
    return lines


def _for_book(book: str | None) -> str:
    """` for book 'b'` when `--book` named one, else nothing (H1's output keeps
    its bytes)."""
    return "" if book is None else f" for book {book!r}"


def _break_lines(data: ops.OpsData) -> list[str]:
    """`paper status --book`'s "Open breaks" block (#2266 item 12): one line per
    open break, then the window's closed count; nothing when the window has none."""
    if data.breaks_error is not None:
        return [f"open breaks: could not be read ({data.breaks_error})"]
    if not data.breaks and not data.closed_breaks:
        return []
    lines = [f"Open breaks ({len(data.breaks)}; {data.closed_breaks} closed in this window):"]
    for b in data.breaks:
        size = "unpriced" if b.dollar_size is None else f"{b.dollar_size:.2f}"
        lines.append(
            f"  {b.break_id} {'/'.join(b.kinds)} {b.name}: size {size}; first seen "
            f"{b.first_seen_session}; age {b.age}; cause {b.cause or '-'}; {b.state}"
            + ("; restricted" if b.restricted else "")
        )
    return lines


def _exam_status_lines(
    s: Settings, windows: Sequence[journal.PaperWindowRow], now: datetime, *, per_book: bool
) -> list[str]:
    """`paper status`'s exam lines (plan T381a; ADR 0016 decision 1, #3146): one per
    book's latest window, then the budget line. A pass is read only from
    `origin/main`'s copy of the ledger, as git last fetched it (no fetch here)."""
    ledger = window.committed_ledger(window.read_ledger_texts(fetch=False))
    with open_read_only(s) as conn:
        lines = [
            (f"book {w.book_id}; " if per_book else "")
            + book_stats.exam_line(conn, s, w, ledger, now=now)
            for w in windows
        ]
        lines.append(book_stats.exam_budget_line(conn, ledger))
    return lines


def _status_lines(
    data: ops.OpsData,
    book: str | None = None,
    fill_slippage: paper_slippage.Slippage | None = None,
    short_values: tuple[float | None, float] | None = None,
) -> list[str]:
    """`paper status`: the operations page's numbers (spec req 12), one per line."""
    if data.journal_outdated is not None:
        return [f"paper status: {data.journal_outdated}"]
    if data.window is None:
        return ["paper status: no paper window yet" + _for_book(book)]
    state = data.switch_state
    switch_text = "n/a" if state is None else ("engaged" if state.engaged else "released")
    causes = plain.plain_causes(state.causes) if state is not None and state.causes else "-"
    recon = data.reconciliation
    lines = [
        f"window {data.window.window_id} (first rebalance {data.window.first_rebalance_session})",
        f"as of {_et(data.as_of)}; last updated {_et(data.last_updated)}"
        + ("; STALE: no run for S-1" if data.stale else ""),
        f"positions {data.positions_count} (value {data.positions_value:.2f}); open orders "
        f"{data.open_orders_count}; targets {data.targets_count}",
        *(
            [
                "short value: broker "
                + ("n/a" if short_values[0] is None else f"{short_values[0]:.2f}")
                + f"; ledger {short_values[1]:.2f}"
            ]
            if short_values is not None
            else []
        ),
        *([_FILLS_NOTE] if data.open_orders_count and data.last_run_kind == "rebalance" else []),
        f"kill switch {switch_text} (causes: {causes})",
        "reconciliation "
        + ("n/a" if recon is None else f"{recon.reconciliation_id} {recon.status} at {recon.at}"),
        *_break_lines(data),
        *paper_slippage.slippage_report_lines(fill_slippage),
        *(item.line for item in data.overdue_delisting),
        *_edgar_age_lines(data.edgar_age),
        f"alerts ({len(data.alerts)}{', capped' if data.alerts_capped else ''}):",
    ]
    if message := paper_message.owner_message(data.last_run_message):
        lines.insert(-1, f"last run: {message}")
    lines += [f"  #{a.alert_id} {a.at} {a.kind} {a.session}: {a.message}" for a in data.alerts]
    return lines


# --- Phase 4: paper lots-reconcile (plan T90) -------------------------------------

#: `paper lots-reconcile` exits this on any difference (an unmatched row is one).
LOTS_RECONCILE_DIFFERENCE_EXIT = LotsReconcileExit.DIFFERENCE
#: `paper lots-reconcile`'s exit code per refusal, each distinct (plan T90).
LOTS_RECONCILE_REFUSAL_EXIT: Mapping[str, LotsReconcileExit] = MappingProxyType(
    {
        "unknown_export_format": LotsReconcileExit.UNKNOWN_EXPORT_FORMAT,
        "no_disposals": LotsReconcileExit.NO_DISPOSALS,
        "locked": LotsReconcileExit.LOCKED,
        "no_window": LotsReconcileExit.NO_WINDOW,
        "no_store": LotsReconcileExit.NO_STORE,
        "schema_version": LotsReconcileExit.SCHEMA_VERSION,
    }
)
_NEW_YORK = ZoneInfo("America/New_York")
#: Every table of one lot-ledger set shares the set's stamp, the latest `lots.known_at`
#: of the set's book (`?` is the book; each book's set is its own, #2190).
_LATEST_SET = "known_at = (SELECT max(known_at) FROM lots WHERE book_id = ?)"


class _LotsRefused(Exception):
    """A `paper lots-reconcile` refusal: its `LOTS_RECONCILE_REFUSAL_EXIT` key and message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class _LedgerSet:
    """The latest journaled lot-ledger set, as written, and the windows around it."""

    window_id: int
    window_started: date
    other_windows: tuple[int, ...]  # other windows reaching the tax year
    lots: list[journal.LotRow]
    disposals: list[journal.DisposalRow]
    flags: list[journal.WashSaleFlagRow]


def _set_rows(
    conn: duckdb.DuckDBPyConnection, row_type: Any, order: str, book_id: str
) -> list[Any]:
    """`row_type`'s rows of `book_id`'s latest lot-ledger set, exactly as written."""
    names = [f.name for f in fields(row_type)]
    columns = ", ".join(f'"{name}"' for name in names)
    if row_type is journal.WashSaleFlagRow:  # no book column: the book's disposals
        book = "disposal_id IN (SELECT disposal_id FROM disposals WHERE book_id = ?) AND "
    else:
        book = "book_id = ? AND "
    params = [book_id, book_id]
    rows = conn.execute(
        f"SELECT {columns} FROM {row_type.TABLE} WHERE {book}{_LATEST_SET} ORDER BY {order}",
        params,
    ).fetchall()
    return [row_type(**dict(zip(names, row, strict=True))) for row in rows]


def _local(at: datetime) -> date:
    return at.astimezone(_NEW_YORK).date()


def _read_ledger_set(conn: duckdb.DuckDBPyConnection, tax_year: int, book_id: str) -> _LedgerSet:
    """`book_id`'s latest lot-ledger set, the window it belongs to (the book's
    last window started by the set's stamp) and every other window of the book
    that reaches the tax year, or a `no_window` refusal. Read-only."""
    try:
        journal.require_journal(conn)
    except journal.JournalNotInitialised:
        raise _LotsRefused("no_window", "no_window: the store has no paper journal") from None
    except schema.SchemaVersionError as exc:
        raise _LotsRefused("schema_version", f"schema_version: {exc}") from None
    windows = [
        (int(w), s)
        for w, s in conn.execute(
            "SELECT window_id, started_at FROM paper_windows WHERE book_id = ? ORDER BY window_id",
            [book_id],
        ).fetchall()
    ]
    if not windows:
        raise _LotsRefused("no_window", f"no_window: no paper window was ever started in {book_id}")
    stamp_row = conn.execute(
        "SELECT max(known_at) FROM lots WHERE book_id = ?", [book_id]
    ).fetchone()
    stamp = None if stamp_row is None else stamp_row[0]
    started = [(w, s) for w, s in windows if stamp is None or s <= stamp]
    window_id, window_started = (started or windows)[-1]
    ended = {
        int(w): _local(at)
        for w, at in conn.execute(
            'SELECT window_id, min("at") FROM paper_window_stops WHERE state IN (SELECT unnest(?)) '
            "GROUP BY window_id",
            [list(journal.CLOSING_STOP_STATES)],
        ).fetchall()
    }
    others = tuple(
        w
        for w, s in windows
        if w != window_id
        and _local(s).year <= tax_year
        and (w not in ended or ended[w].year >= tax_year)
    )
    return _LedgerSet(
        window_id=window_id,
        window_started=_local(window_started),
        other_windows=others,
        lots=_set_rows(conn, journal.LotRow, "lot_id", book_id),
        disposals=_set_rows(conn, journal.DisposalRow, "disposal_id", book_id),
        flags=_set_rows(conn, journal.WashSaleFlagRow, "flag_id", book_id),
    )


def _row_text(row: BrokerLotRow) -> str:
    cusip = f" ({row.cusip})" if row.cusip else ""
    return f"{row.symbol}{cusip} {row.trade_date} qty {row.quantity}"


def _lots_report_lines(report: lots_reconcile.Report, ledger: _LedgerSet) -> list[str]:
    """Every difference with both figures, every expected difference, every
    unmatched row on either side, then the result."""
    symbol = {lot.lot_id: lot.symbol for lot in ledger.lots}
    disallowed = lots_reconcile.disallowed_by_disposal(ledger.flags)
    lines = [f"matched: {len(report.matched)}"]
    for m in report.matched:
        lot = f"lot {m.lot_id}, {symbol[m.lot_id]}"
        head = f"disposal {m.disposal_id} ({lot}) <- {_row_text(m.row)}"
        lines.extend(
            f"difference: {head}: {d.figure} broker {d.broker} ledger {d.ledger}"
            for d in m.mismatches
        )
        lines.extend(
            f"expected (carry-forward not modelled): {head}: {d.figure} "
            f"broker {d.broker} ledger {d.ledger}"
            for d in m.expected
        )
    lines.extend(
        f"unmatched export row: {_row_text(row)} proceeds {row.proceeds} "
        f"cost basis {row.cost_basis} box 1g {row.disallowed_loss}"
        for row in report.unmatched_rows
    )
    for d in report.unmatched_disposals:
        figures = lots_reconcile.ledger_figures(d, disallowed)
        lines.append(
            f"unmatched ledger disposal: {d.disposal_id} (lot {d.lot_id}, {symbol[d.lot_id]}) "
            f"{d.trade_date_local} qty {d.quantity} "
            + " ".join(f"{name} {figures[name]}" for name in lots_reconcile.FIGURES)
        )
    lines.append(f"result: {'clean' if report.clean else 'differences'}")
    return lines


# --- backtest: index-check (plan T245) ---------------------------------------------

#: The cell of a protected row's level column: the level is withheld (spec #1598, item 5).
_LEVEL_WITHHELD = "\u00b7"


def _pct(x: float | None) -> str:
    return "" if x is None else f"{x * 100:+.2f}%"


def _levels(row: ic.MonthRow | ic.YearRow) -> list[str]:
    """The four level cells (EW, its benchmark, CW, its benchmark): `·` for a protected
    row, whose type has no level field."""
    if isinstance(row, ic.DevMonthRow | ic.DevYearRow):
        return [
            _pct(row.equal_return),
            _pct(row.equal_bench_return),
            _pct(row.cap_return),
            _pct(row.cap_bench_return),
        ]
    return [_LEVEL_WITHHELD] * 4


def _grid(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """A ` | `-separated table with padded columns."""
    widths = [
        max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)
    ]

    def line(cells: Sequence[str]) -> str:
        return " | ".join(c.ljust(w) for c, w in zip(cells, widths, strict=True)).rstrip()

    return [line(headers), "-+-".join("-" * w for w in widths), *(line(r) for r in rows)]


def _index_check_lines(report: idx.IndexCheckReport, code_version: str) -> list[str]:
    """The printed report (spec #1598, item 6): header, by-year, zone totals, by-month,
    worst months with their names."""
    head = report.header
    eq, cap = head.equal_benchmark, head.cap_benchmark
    edge = (
        f"{head.edge.isoformat()} ({head.edge_source})"
        if head.edge is not None
        else "none in the store (every month is protected)"
    )
    vintage = head.data_vintage.isoformat() if head.data_vintage else "none"
    lines = [
        f"index-check {head.start_month} to {head.end_month} (not a trial, nothing written)",
        f"store: {head.store_path}",
        f"schema version: {head.schema_version}",
        f"code version: {code_version}",
        f"data vintage at close(T_end): {vintage}",
        f"universe: {json.dumps(head.universe, sort_keys=True)}",
        f"adjust.apply_spin_offs: {head.apply_spin_offs}",
        f"edge E: {edge}",
        idx.PROTECTED_LINE,
        idx.CAP_CAVEAT,
        "",
        "by year (levels in percent; `\u00b7` = withheld)",
    ]
    year_headers = [
        "year", "months", "members",
        "EW", eq, f"EW-{eq}", "TE",
        "CW", cap, f"CW-{cap}", "TE",
    ]  # fmt: skip
    year_rows: list[list[str]] = []
    for y in (*report.years, *report.zones):
        if y.year is None:
            label = "protected total" if y.protected else "development total"
            members = ""
        else:
            label, members = str(y.year), str(report.year_members[y.year])
        ew, ewb, cw, cwb = _levels(y)
        year_rows.append(
            [
                label, str(y.months), members,
                ew, ewb, _pct(y.equal_gap), _pct(y.equal_te),
                cw, cwb, _pct(y.cap_gap), _pct(y.cap_te),
            ]
        )  # fmt: skip
    lines += _grid(year_headers, year_rows)
    lines += ["", "by month"]
    month_headers = [
        "month", "members", "n_no_cap",
        "EW", eq, f"EW-{eq}", "CW", cap, f"CW-{cap}", "flags",
    ]  # fmt: skip
    month_rows: list[list[str]] = []
    for m in report.months:
        census = " ".join(f"{k}={v}" for k, v in report.census[m.month].items() if v)
        ew, ewb, cw, cwb = _levels(m)
        month_rows.append(
            [
                m.month, str(m.n_members), str(m.n_no_cap),
                ew, ewb, _pct(m.equal_gap), cw, cwb, _pct(m.cap_gap),
                census or "-",
            ]
        )  # fmt: skip
    lines += _grid(month_headers, month_rows)
    for book, label in ((idx.EQUAL, f"equal weight vs {eq}"), (idx.CAP, f"cap weight vs {cap}")):
        lines += ["", f"worst months, {label} (largest |gap|)"]
        for w in report.worst[book]:
            lines.append(f"{w.month}  gap {_pct(w.gap)}")
            for n in w.names:
                r = f"  r {_pct(n.row.name_return)}" if isinstance(n.row, ic.DevNameRow) else ""
                flags = f"  {' '.join(n.flags)}" if n.flags else ""
                who = f"{n.row.ticker} ({n.row.security_id})"
                lines.append(f"    {who}  c {_pct(n.row.contribution)}{r}{flags}")
    return lines


def _census_sec_forms(
    s: Settings,
    *,
    source: str,
    xml_bytes: int,
    clock: Clock,
    client: httpx.Client | None,
    others: Sequence[bool],
) -> NoReturn:
    """`ingest --census-sec-forms`: walk the full filing index, print the ownership-forms
    census and exit. Opens and writes no store (no lock, no cache): the only I/O is the
    index requests, behind the EDGAR throttle (#2435, T307b)."""
    if any(others) or source not in ("all", "edgar") or xml_bytes <= 0:
        raise _fail(
            "--census-sec-forms stands alone: no other ingest flag, --source all or edgar, "
            "and a positive --census-xml-bytes",
            USAGE_ERROR,
        )
    if _missing_secrets(s, "edgar"):
        raise _fail(
            "missing required secret(s): SEC_EDGAR_USER_AGENT. Set it in .env (see .env.example).",
            USAGE_ERROR,
        )
    now = clock()
    through = (now.year, (now.month - 1) // 3 + 1)

    def fetch(year: int, qtr: int) -> str:
        try:
            return edgar_raw.filing_index_quarter(year, qtr, settings=s, client=client)
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404 and (year, qtr) == through:
                return ""  # the open quarter's index may not exist yet
            raise

    try:
        census = census_filing_index(fetch, through=through)
    except httpx.HTTPError as exc:
        stopped = clean_message(str(exc), s)
        raise _fail(f"--census-sec-forms: the walk stopped: {stopped}", ExitCode.FAILED) from None
    for line in _census_lines(
        census,
        rps=s.edgar.requests_per_second,
        xml_bytes=xml_bytes,
        header_bytes=s.edgar.header_bytes,
    ):
        typer.echo(line)
    raise typer.Exit(ExitCode.FAILED if census.unparsed_rows else ExitCode.OK)


def _census_lines(
    census: FormsCensus, *, rps: float, xml_bytes: int, header_bytes: int
) -> list[str]:
    """The census table: forms per year, requests, and the totals at `rps`."""
    forms = sorted({f for y in census.years for f in y.accessions})
    head = ["year", *forms, "xml_req", "hdr_req", "ciks"]
    rows = [
        [
            str(y.year),
            *(str(y.accessions.get(f, 0)) for f in forms),
            str(y.xml_requests),
            str(y.header_requests),
            str(y.ciks),
        ]
        for y in census.years
    ]
    lines = _grid(head, rows)
    xml = sum(y.xml_requests for y in census.years)
    hdr = sum(y.header_requests for y in census.years)
    est = xml * xml_bytes + hdr * header_bytes
    hours = (census.index_requests + xml + hdr) / rps / 3600
    lines += [
        "",
        f"index: {census.index_requests} requests, {census.index_bytes} bytes (measured)",
        f"xml requests {xml}, header requests {hdr}, one per accession; "
        "submissions fetches are extra",
        f"estimated fetch bytes {est} (assumed {xml_bytes} per XML, "
        f"{header_bytes} per header; not measured)",
        f"hours at {rps:g} requests/second, index plus fetches: {hours:.1f}",
        f"unparsed rows: {census.unparsed_rows}",
    ]
    return lines


def make_app(
    *,
    settings: Callable[[], Settings] = get_settings,
    clock: Clock = utc_now,
    edgar_client: httpx.Client | None = None,
    price_source: Callable[[Settings], PriceSource] | None = None,
    rate_source: Callable[[Settings], RateSource] = lambda s: FredRateSource(settings=s),
    assets_source: Callable[[Settings, Clock], alpaca_raw.AssetsFetch] = (
        lambda s, c: alpaca_raw.assets_all(s, clock=c)
    ),
    launcher: Launcher = subprocess.call,
    parse_export: Callable[[Path], list[BrokerLotRow]] = parse_broker_export,
    sweep_clock: lab.Clock | None = None,
    broker: BrokerFactory = build_broker,
    model_client: job.ClientFactory = job.CLIENT_FACTORY,
    icloud: archive_cmd.IcloudFactory = archive_cmd.default_icloud,
) -> typer.Typer:
    """The `tradepartner` Typer app over the given edges (module docstring)."""
    app = typer.Typer(no_args_is_help=True, add_completion=False, pretty_exceptions_enable=False)

    @app.command("jobs", rich_help_panel=_PANEL_BY_COMMAND["jobs"])
    def jobs(
        stack: Annotated[
            int | None, typer.Option("--stack", help="dump a running job's stack")
        ] = None,
    ) -> None:
        """Inspect store-free progress files or request a running job's stack."""
        s = settings()
        if stack is not None:
            try:
                typer.echo(request_stack(s, stack))
            except StackRequestError as exc:
                raise _fail(str(exc), USAGE_ERROR if exc.usage else ExitCode.FAILED) from None
            return
        found = read_jobs(s)
        for job_name, row, stale in found:
            done, total = row.get("done"), row.get("total")
            percent = (
                f"{100 * done / total:.1f}%"
                if isinstance(done, int) and isinstance(total, int) and total > 0
                else "—"
            )
            rate = row.get("rate")
            eta = row.get("eta")
            shown_rate = f"{rate:.2f}/s" if isinstance(rate, (float, int)) else "—"
            shown_eta = f"{eta:.0f}s" if isinstance(eta, (float, int)) else "—"
            typer.echo(
                f"{job_name} pid={row.get('pid')} {row.get('phase')} {percent} "
                f"rate={shown_rate} ETA={shown_eta} "
                f"{'stale' if stale else row.get('status', 'running')}"
            )

    @app.command(rich_help_panel=_PANEL_BY_COMMAND["ingest"])
    def ingest(
        source: Annotated[
            str,
            typer.Option(
                help="alpaca, edgar, fred, alpaca_assets, openfigi or all",
                show_default=True,
            ),
        ] = "all",
        backfill_: Annotated[
            bool, typer.Option("--backfill", help="backfill from --since, resuming")
        ] = False,
        since: Annotated[str | None, typer.Option(help="backfill start, YYYY-MM-DD")] = None,
        actions_backfill: Annotated[
            bool,
            typer.Option("--actions-backfill", help="scan spin-offs and name changes by month"),
        ] = False,
        name_changes_only: Annotated[
            bool,
            typer.Option(
                "--name-changes-only",
                help="with --actions-backfill: name changes only, from "
                "alpaca.name_change_backfill_floor (#3054)",
            ),
        ] = False,
        through: Annotated[
            str | None, typer.Option("--through", help="last actions process date, YYYY-MM-DD")
        ] = None,
        dry_run: Annotated[bool, typer.Option(help="roll every chunk back")] = False,
        fill_holes_: Annotated[
            bool,
            typer.Option(
                "--fill-holes",
                help="with --backfill: refetch committed months' missing bars (#831)",
            ),
        ] = False,
        security: Annotated[
            list[str] | None,
            typer.Option(
                "--security",
                help="with --fill-holes: only this security_id's holes (repeatable, or ID,ID)",
            ),
        ] = None,
        bulk_from_cache: Annotated[
            bool,
            typer.Option(
                "--bulk-from-cache",
                help="company facts from the cached companyfacts.zip, no request for it (#660)",
            ),
        ] = False,
        rebuild_statement_facts: Annotated[
            bool,
            typer.Option(
                "--rebuild-statement-facts",
                help="delete and re-ingest statement_facts in the EDGAR chunk (#660)",
            ),
        ] = False,
        rebuild_filing_events: Annotated[
            bool,
            typer.Option(
                "--rebuild-filing-events",
                help="delete and re-ingest filing_events in the EDGAR chunk (#1458)",
            ),
        ] = False,
        rebuild_classifications: Annotated[
            bool,
            typer.Option(
                "--rebuild-classifications",
                help="delete and rewrite the covered securities' classifications (#1541)",
            ),
        ] = False,
        rebuild_index: Annotated[
            bool,
            typer.Option("--rebuild-index", help="seed or repair the EDGAR filing index"),
        ] = False,
        statement_backfill: Annotated[
            bool,
            typer.Option(
                "--statement-backfill",
                help="fill statement_facts for added statement names only (#2826); "
                "--source edgar --bulk-from-cache",
            ),
        ] = False,
        restamp_from: Annotated[
            Path | None,
            typer.Option(
                "--restamp-from",
                help="move stored stamps per a stamps-repair manifest CSV (#1382); --source edgar",
            ),
        ] = None,
        restamp_window_earlier_ok: Annotated[
            Path | None,
            typer.Option(
                "--restamp-window-earlier-ok",
                help=(
                    "a passing pre-check JSON (scripts/restamp_precheck.py) that lets in-window "
                    "late stamps move earlier to their SGML time (#1497); with --restamp-from"
                ),
            ),
        ] = None,
        import_dir: Annotated[
            Path | None,
            typer.Option(
                "--import-dir",
                help=(
                    "apply the recorder's assets-*.json.gz files as borrow snapshots, "
                    "no request (#1506); with --source alpaca_assets"
                ),
            ),
        ] = None,
        census_sec_forms: Annotated[
            bool,
            typer.Option(
                "--census-sec-forms",
                help=(
                    "read-only census of the full filing index: ownership forms per year, "
                    "requests, bytes and hours at the EDGAR rate limit; opens no store (#2435)"
                ),
            ),
        ] = False,
        census_xml_bytes: Annotated[
            int,
            typer.Option(
                "--census-xml-bytes",
                help="with --census-sec-forms: the assumed size of one filing XML, in bytes",
            ),
        ] = CENSUS_XML_BYTES_ASSUMED,
        sec_forms_only: Annotated[
            bool,
            typer.Option(
                "--sec-forms-only",
                help=(
                    "with --source edgar: only the SEC ownership forms backfill, from "
                    "events.sec_forms_backfill_start, no full EDGAR pass (#2624)"
                ),
            ),
        ] = False,
        sec_forms_since: Annotated[
            str | None,
            typer.Option(
                "--sec-forms-since",
                help=(
                    "with --source edgar: catch up only the current SEC forms (Form 4 and "
                    "13D) filed from this date (YYYY-MM-DD) to today, one committed day at "
                    "a time; never the history (#4096)"
                ),
            ),
        ] = None,
    ) -> None:
        """Bring the store up to the expected session, or backfill it."""
        if source not in ("all", *SOURCES, ASSETS_SOURCE, "openfigi"):
            raise _input_fail(
                "--source must be all, "
                f"{' or '.join((*SOURCES, ASSETS_SOURCE, 'openfigi'))}; got {source!r}",
                settings,
            )
        if census_sec_forms:
            _census_sec_forms(
                settings(),
                source=source,
                xml_bytes=census_xml_bytes,
                clock=clock,
                client=edgar_client,
                others=(
                    backfill_, since is not None, actions_backfill, through is not None, dry_run,
                    fill_holes_, security is not None, bulk_from_cache, rebuild_statement_facts,
                    rebuild_filing_events, rebuild_classifications, rebuild_index,
                    statement_backfill, restamp_from is not None,
                    restamp_window_earlier_ok is not None, import_dir is not None,
                    sec_forms_only,
                ),
            )  # fmt: skip
        if sec_forms_since is not None and (
            source != "edgar"
            or sec_forms_only
            or any(
                (
                    backfill_, since is not None, actions_backfill, through is not None, dry_run,
                    fill_holes_, security is not None, bulk_from_cache, rebuild_statement_facts,
                    rebuild_filing_events, rebuild_classifications, rebuild_index,
                    statement_backfill, restamp_from is not None,
                    restamp_window_earlier_ok is not None, import_dir is not None,
                )
            )
        ):  # fmt: skip
            raise _fail("--sec-forms-since needs --source edgar and no other flag", USAGE_ERROR)
        forms_since: date | None = None
        if sec_forms_since is not None:
            try:
                forms_since = date.fromisoformat(sec_forms_since)
            except ValueError:
                raise _input_fail(
                    f"--sec-forms-since must be YYYY-MM-DD, got {sec_forms_since!r}", settings
                ) from None
        if sec_forms_only and (
            source != "edgar"
            or any(
                (
                    backfill_, since is not None, actions_backfill, through is not None, dry_run,
                    fill_holes_, security is not None, bulk_from_cache, rebuild_statement_facts,
                    rebuild_filing_events, rebuild_classifications, rebuild_index,
                    statement_backfill, restamp_from is not None,
                    restamp_window_earlier_ok is not None, import_dir is not None,
                )
            )
        ):  # fmt: skip
            raise _fail(
                "--sec-forms-only needs --source edgar and no other flag "
                "(it starts at events.sec_forms_backfill_start)",
                USAGE_ERROR,
            )
        if import_dir is not None and source != ASSETS_SOURCE:
            raise _fail(f"--import-dir needs --source {ASSETS_SOURCE}", USAGE_ERROR)
        if source == ASSETS_SOURCE and backfill_:
            raise _fail(f"--source {ASSETS_SOURCE} has no backfill", USAGE_ERROR)
        if source == "openfigi" and backfill_:
            raise _fail("--source openfigi has no backfill", USAGE_ERROR)
        if actions_backfill:
            if source != "alpaca" or backfill_ or fill_holes_:
                raise _fail(
                    "--actions-backfill needs --source alpaca without --backfill or --fill-holes",
                    USAGE_ERROR,
                )
            if since is None:
                raise _fail("--actions-backfill needs --since", USAGE_ERROR)
        elif name_changes_only:
            raise _fail("--name-changes-only needs --actions-backfill", USAGE_ERROR)
        elif backfill_ != (since is not None):
            raise _fail("--backfill and --since go together", USAGE_ERROR)
        if through is not None and not actions_backfill:
            raise _fail("--through needs --actions-backfill", USAGE_ERROR)
        if fill_holes_ and not backfill_:
            raise _fail("--fill-holes needs --backfill and --since", USAGE_ERROR)
        if fill_holes_ and source != "alpaca":
            raise _fail("--fill-holes refetches prices only: pass --source alpaca", USAGE_ERROR)
        if backfill_ and dry_run and not fill_holes_ and source != "fred":
            raise _fail("--dry-run is not available with --backfill", USAGE_ERROR)
        for flag, given in (
            ("--bulk-from-cache", bulk_from_cache),
            ("--rebuild-statement-facts", rebuild_statement_facts),
            ("--rebuild-filing-events", rebuild_filing_events),
            ("--rebuild-classifications", rebuild_classifications),
            ("--rebuild-index", rebuild_index),
            ("--statement-backfill", statement_backfill),
        ):
            if given and (backfill_ or source in ("alpaca", "fred", ASSETS_SOURCE, "openfigi")):
                raise _fail(f"{flag} is for a session ingest with the edgar source", USAGE_ERROR)
        if rebuild_index and source != "edgar":
            raise _fail("--rebuild-index needs --source edgar", USAGE_ERROR)
        if rebuild_index and (
            rebuild_statement_facts
            or rebuild_filing_events
            or rebuild_classifications
            or restamp_from is not None
        ):
            raise _fail(
                "--rebuild-index cannot be combined with other rebuild or restamp flags",
                USAGE_ERROR,
            )
        if statement_backfill and (
            source != "edgar"
            or not bulk_from_cache
            or rebuild_statement_facts
            or rebuild_filing_events
            or rebuild_classifications
            or rebuild_index
            or restamp_from is not None
        ):
            raise _fail(
                "--statement-backfill needs --source edgar and --bulk-from-cache, "
                "and no other rebuild or restamp flag",
                USAGE_ERROR,
            )
        restamp: list[ManifestRow] | None = None
        restamped: list[RestampResult] = []
        if restamp_from is not None:
            if backfill_ or source != "edgar":
                raise _fail(
                    "--restamp-from needs a session ingest with --source edgar", USAGE_ERROR
                )
            try:
                restamp = read_manifest(restamp_from)
            except (OSError, ValueError, KeyError) as exc:
                raise _input_fail(f"--restamp-from: {exc}", settings) from None
        window_ok: WindowEarlierOk | None = None
        if restamp_window_earlier_ok is not None:
            if restamp_from is None:
                raise _fail("--restamp-window-earlier-ok needs --restamp-from", USAGE_ERROR)
            try:
                window_ok = WindowEarlierOk.read(
                    restamp_window_earlier_ok, release=manifest_release(restamp_from)
                )
            except (OSError, ValueError, TypeError) as exc:
                raise _input_fail(f"--restamp-window-earlier-ok: {exc}", settings) from None
        named: list[str] | None = None
        if security is not None:
            if not fill_holes_:
                raise _fail("--security needs --fill-holes", USAGE_ERROR)
            named = [part.strip() for value in security for part in value.split(",")]
            if not all(named):
                raise _input_fail(f"--security takes non-blank ids, got {security!r}", settings)
        start: date | None = None
        if since is not None:
            try:
                start = date.fromisoformat(since)
            except ValueError:
                raise _input_fail(f"--since must be YYYY-MM-DD, got {since!r}", settings) from None
        through_date: date | None = None
        if through is not None:
            try:
                through_date = date.fromisoformat(through)
            except ValueError:
                raise _input_fail(
                    f"--through must be YYYY-MM-DD, got {through!r}", settings
                ) from None
        base = settings()  # the edges get the caller's own Settings; only the store wait differs
        s = _writer_settings(base)
        scheduled_ingest = (
            source == "all"
            and start is None
            and not dry_run
            and restamp is None
            and not (
                rebuild_statement_facts
                or rebuild_filing_events
                or rebuild_classifications
                or rebuild_index
            )
        )
        if (refusal := ingest_floor_refusal(s)) is not None:
            # Before any store write, so it can never fire mid-write (#2454).
            if scheduled_ingest:
                heartbeat.ping(s, "ingest", ok=False)  # same shape as the scheduled job (#2155)
            raise _fail(refusal, ExitCode.FAILED)
        # #4153: under `all` EDGAR runs only with `ingest.session_edgar` (or a rebuild
        # flag, which needs it); otherwise it is the EDGAR job's, after this one.
        session_edgar = s.ingest.session_edgar or (
            rebuild_statement_facts or rebuild_filing_events or rebuild_classifications
        )
        if scheduled_ingest and (
            unreachable := wait_for_hosts(
                [
                    host
                    for host in s.ingest.network_wait_hosts
                    if session_edgar or not host.endswith("sec.gov")
                ],
                max_wait_seconds=s.ingest.network_wait_seconds,
                initial_delay_seconds=s.ingest.network_wait_initial_delay_seconds,
            )
        ):
            typer.echo(unreachable, err=True)  # #3551: go on; the sources fail with their rows
        if sec_forms_only and not s.events.sec_forms_enabled:
            raise _fail("--sec-forms-only needs events.sec_forms_enabled", USAGE_ERROR)
        if forms_since is not None and not s.events.sec_forms_enabled:
            raise _fail("--sec-forms-since needs events.sec_forms_enabled", USAGE_ERROR)
        if source == "openfigi" and not s.openfigi.enabled:
            raise _fail("--source openfigi needs openfigi.enabled=true", USAGE_ERROR)
        if actions_backfill:
            assert start is not None
            floor_name, floor = (
                ("name_change_backfill_floor", s.alpaca.name_change_backfill_floor)
                if name_changes_only
                else ("actions_backfill_floor", s.alpaca.actions_backfill_floor)
            )
            if start < floor:
                raise _fail(
                    f"--since before alpaca.{floor_name} {floor} is refused",
                    USAGE_ERROR,
                )
            if through_date is not None and through_date < start:
                raise _fail("--through must be on or after --since", USAGE_ERROR)
        if rebuild_statement_facts and not s.edgar.statement_facts_enabled:
            raise _fail(
                "--rebuild-statement-facts needs edgar.statement_facts_enabled", USAGE_ERROR
            )
        if rebuild_filing_events and not s.edgar.filing_events_enabled:
            raise _fail("--rebuild-filing-events needs edgar.filing_events_enabled", USAGE_ERROR)
        if fill_holes_ and (absent := _store_missing(s)) is not None:
            raise absent
        if import_dir is None and not (fill_holes_ and dry_run):
            missing = _missing_secrets(s, source)
            if missing:
                raise _fail(
                    f"missing required secret(s): {', '.join(missing)}. "
                    "Set them in .env (see .env.example).",
                    USAGE_ERROR,
                )
        if base.edgar.units_enabled and (rebuild_index or statement_backfill):
            # #4035 req 15: v2 routes the seed to the index quarters then every CIK's
            # units, and the statement backfill to the statements units.
            _maintain_run(
                base,
                stages=(maintain_module.STAGES if rebuild_index else ("statements",)),
                max_minutes=None,
                dry_run=dry_run,
                adopt=False,
                bulk_from_cache=bulk_from_cache,
            )
        if statement_backfill:
            # #2826: before the migration, so a refused backfill writes nothing.
            try:
                backfill_refusal = statement_backfill_refusal(s)
            except StoreLockedError as exc:
                raise _fail(_scrubbed(f"refused: {exc}", s), ExitCode.FAILED) from None
            if backfill_refusal is not None:
                raise _fail(f"refused: {backfill_refusal}", ExitCode.FAILED)
        try:
            if dry_run:
                if Path(s.store.path).is_file():
                    with open_read_only(s) as conn:
                        stored = schema.stored_version(conn)
                    if stored != schema.CURRENT_SCHEMA_VERSION:
                        raise schema.SchemaVersionError(
                            f"store at schema {stored}, code at {schema.CURRENT_SCHEMA_VERSION}: "
                            "run `tradepartner ingest` without --dry-run first"
                        )
            else:
                store_migrate.migrate(s)
        except (
            schema.SchemaVersionError,
            store_backup_module.BackupError,
            StoreLockedError,
        ) as exc:
            if scheduled_ingest:
                heartbeat.ping(s, "ingest", ok=False)
            raise _fail(_scrubbed(f"refused: {exc}", s), ExitCode.FAILED) from None
        if fill_holes_ and start is not None and dry_run:  # fetches nothing: no secret needed
            listed = fill_holes(
                s,
                prices=_NoPrices(),
                since=start,
                clock=clock,
                dry_run=True,
                securities=named,
            )
            _print_holes(listed)
            raise typer.Exit(listed.exit_code)
        if import_dir is not None:  # no request: no secret needed
            try:
                imported = import_assets(s, import_dir, clock=clock, dry_run=dry_run)
            except NotADirectoryError as exc:
                raise _fail(_scrubbed(f"--import-dir: {exc}", s), USAGE_ERROR) from None
            _print_import(imported)
            raise typer.Exit(imported.exit_code)
        if actions_backfill:
            assert start is not None
            result = ingest_actions_backfill(
                s,
                since=start,
                through=through_date,
                clock=clock,
                dry_run=dry_run,
                name_changes_only=name_changes_only,
            )
            _print_result(result)
            raise typer.Exit(result.exit_code)
        all_rates: RateSource | None = None
        if source == "all":
            if _blank(s.fred_api_key):
                typer.echo("fred skipped: set FRED_API_KEY to enable rate ingest")
            elif start is None and not rates_seeded(s):
                typer.echo(
                    "fred skipped: run ingest --source fred --backfill --since YYYY-MM-DD first"
                )
            else:
                all_rates = rate_source(s)
        if source == "fred":
            result = ingest_rates(s, rate_source(s), since=start, clock=clock, dry_run=dry_run)
            _print_result(result)
            raise typer.Exit(result.exit_code)
        if source == ASSETS_SOURCE:
            result = ingest_assets(
                s, lambda: assets_source(base, clock), clock=clock, dry_run=dry_run
            )
            _print_result(result)
            raise typer.Exit(result.exit_code)
        if source == "openfigi":
            result = ingest_openfigi(s, clock=clock, dry_run=dry_run)
            _print_result(result)
            raise typer.Exit(result.exit_code)
        filings = EdgarFilingSource(
            s,
            client=edgar_client,
            clock=clock,
            reuse_cached=bulk_from_cache,
            statement_backfill=statement_backfill,
            event_forms=s.edgar.event_forms,
            prefer_stored_index=restamp is not None or rebuild_classifications,
        )
        if sec_forms_only:
            show_ingest_progress()
            with stack_dump(s):  # #4074: a look-in dumps the stack, never kills
                result = ingest_sec_forms(s, filings, clock=clock)
            _print_result(result)
            raise typer.Exit(result.exit_code)
        if forms_since is not None:
            show_ingest_progress()
            try:
                with stack_dump(s):  # #4074
                    result = ingest_sec_forms_current(s, filings, since=forms_since, clock=clock)
            except ValueError as exc:
                raise _fail(str(exc), USAGE_ERROR) from None
            finally:
                _close_source(filings)
            _print_result(result)
            raise typer.Exit(result.exit_code)
        prices = (
            price_source(s)
            if price_source
            else StorePriceSource(s, clock=clock, fill_handovers=fill_holes_)
        )
        if fill_holes_ and start is not None:
            filled = fill_holes(
                s,
                prices=prices,
                since=start,
                clock=clock,
                securities=named,
                progress=typer.echo,  # one line per month as it ends (#3234)
            )
            _print_holes(filled)
            raise typer.Exit(filled.exit_code)
        if start is not None:
            result = backfill(
                s, prices=prices, filings=filings, since=start, source=source, clock=clock
            )
            # The final sec_forms chunk never gates FRED (#3949, #3888 part a).
            if (
                source == "all"
                and IngestResult(tuple(r for r in result.runs if r.source != SEC_FORMS_SOURCE)).ok
                and all_rates is not None
            ):
                fred = ingest_rates(s, all_rates, since=start, clock=clock)
                result = IngestResult(result.runs + fred.runs)
        else:
            # Only the scheduled job's shape pings its check: a one-source, dry, restamp
            # or rebuild run must not report the 18:30 job as done (#2155).
            scheduled_shape = (
                source == "all"
                and not dry_run
                and restamp is None
                and not (
                    rebuild_statement_facts
                    or rebuild_filing_events
                    or rebuild_classifications
                    or rebuild_index
                )
            )
            try:
                with stack_dump(s):  # #4074: SIGUSR1 dumps every stage's stack, never kills
                    result = ingest_session(
                        s,
                        prices=prices,
                        filings=filings,
                        rates=all_rates,
                        source=source,
                        clock=clock,
                        dry_run=dry_run,
                        rebuild_statement_facts=rebuild_statement_facts,
                        rebuild_filing_events=rebuild_filing_events,
                        rebuild_classifications=rebuild_classifications,
                        rebuild_index=rebuild_index,
                        statement_backfill=statement_backfill,
                        restamp=restamp,
                        on_restamp=restamped.append,
                        restamp_window_ok=window_ok,
                        assets=lambda: assets_source(base, clock),
                        edgar=session_edgar,
                    )
            except Exception:
                if scheduled_shape:
                    heartbeat.ping(s, "ingest", ok=False)  # off-Mac dead-man's switch (#2155)
                raise
            finally:
                _close_source(filings)
            if scheduled_shape:
                heartbeat.ping(s, "ingest", ok=result.exit_code == 0)
        _print_result(result)
        for done in restamped:
            _print_restamp(done, committed=result.ok and not dry_run)
        raise typer.Exit(result.exit_code)

    def _maintain_run(
        s: Settings,
        *,
        stages: Sequence[str],
        max_minutes: float | None,
        dry_run: bool,
        adopt: bool,
        bulk_from_cache: bool,
    ) -> None:
        """`maintain`, and the flag-on routes of `ingest --rebuild-index` and
        `--statement-backfill` (#4035 req 15): one process of its own, since its DuckDB
        caps apply to the whole process (#4067)."""
        if not dry_run and (refusal := ingest_floor_refusal(s)) is not None:
            raise _fail(refusal, ExitCode.FAILED)
        if not Path(s.store.path).is_file() and (adopt or dry_run):
            raise _fail(f"refused: no store at {s.store.path}", ExitCode.FAILED)
        try:
            if dry_run:
                with open_read_only(s) as conn:
                    stored = schema.stored_version(conn)
                if stored != schema.CURRENT_SCHEMA_VERSION:
                    raise schema.SchemaVersionError(
                        f"store at schema {stored}, code at {schema.CURRENT_SCHEMA_VERSION}: "
                        "run `tradepartner maintain` without --dry-run first"
                    )
            else:
                store_migrate.migrate(s)
        except (
            schema.SchemaVersionError,
            store_backup_module.BackupError,
            StoreLockedError,
        ) as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), ExitCode.FAILED) from None
        if adopt:
            try:
                maintain_module.adopt(s, clock=clock, dry_run=dry_run, echo=typer.echo)
            except StoreLockedError as exc:
                raise _fail(_scrubbed(f"refused: {exc}", s), ExitCode.FAILED) from None
            raise typer.Exit(ExitCode.OK)
        missing = _missing_secrets(s, "edgar")
        if missing:
            raise _fail(
                f"missing required secret(s): {', '.join(missing)}. "
                "Set them in .env (see .env.example).",
                USAGE_ERROR,
            )

        clients: list[httpx.Client] = []

        def adapter() -> EdgarFilingSource:
            client = edgar_client
            if client is None:  # the adapter never closes a client it made: we do
                client = httpx.Client(timeout=s.edgar.request_timeout_seconds)
                clients.append(client)
            return EdgarFilingSource(
                s,
                client=client,
                clock=clock,
                reuse_cached=bulk_from_cache,
                event_forms=s.edgar.event_forms,
            )

        filings = adapter()
        try:
            result = maintain_module.run_maintain(
                s,
                filings,
                clock=clock,
                stages=stages,
                max_minutes=max_minutes,
                dry_run=dry_run,
                echo=typer.echo,
                renew=adapter,
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), ExitCode.FAILED) from None
        finally:
            _close_source(filings)
            for client in clients:
                client.close()
        raise typer.Exit(result.exit_code)

    @app.command("maintain", rich_help_panel=_PANEL_BY_COMMAND["maintain"])
    def maintain_(
        stage: Annotated[
            list[str] | None,
            typer.Option(
                "--stage",
                help=f"only these stages (repeatable): {', '.join(maintain_module.STAGES)}",
            ),
        ] = None,
        max_minutes: Annotated[
            float | None,
            typer.Option("--max-minutes", help="stop between batches after this many minutes"),
        ] = None,
        adopt: Annotated[
            bool,
            typer.Option("--adopt", help="one-time: ledger rows for what the store proves"),
        ] = False,
        dry_run: Annotated[
            bool, typer.Option("--dry-run", help="report the queue or adoption; write nothing")
        ] = False,
        bulk_from_cache: Annotated[
            bool,
            typer.Option(
                "--bulk-from-cache",
                help="company facts from the cached companyfacts.zip, no request for it",
            ),
        ] = False,
    ) -> None:
        """Process stale and pending EDGAR units in small, resumable, yielding batches."""
        stages = tuple(stage or maintain_module.STAGES)
        if unknown := sorted(set(stages) - set(maintain_module.STAGES)):
            raise _fail(
                f"--stage must be among {', '.join(maintain_module.STAGES)}; got {unknown}",
                USAGE_ERROR,
            )
        if max_minutes is not None and not 0 < max_minutes < float("inf"):
            raise _fail(f"--max-minutes must be positive, got {max_minutes}", USAGE_ERROR)
        if adopt and (stage or max_minutes is not None or bulk_from_cache):
            raise _fail("--adopt takes only --dry-run", USAGE_ERROR)
        _maintain_run(
            settings(),
            stages=stages,
            max_minutes=max_minutes,
            dry_run=dry_run,
            adopt=adopt,
            bulk_from_cache=bulk_from_cache,
        )

    data_app = typer.Typer(no_args_is_help=True, help="Data processing state.")

    @data_app.command("units")
    def data_units(
        stage: Annotated[
            list[str] | None,
            typer.Option("--stage", help="only these stages (repeatable)"),
        ] = None,
    ) -> None:
        """Print the unit ledger's census: units by stage, status and rules digest."""
        s = settings()
        stages = tuple(stage or maintain_module.STAGES)
        if unknown := sorted(set(stages) - set(maintain_module.STAGES)):
            raise _fail(f"--stage: unknown stage(s) {unknown}", USAGE_ERROR)
        if not Path(s.store.path).is_file():
            raise _fail(f"refused: no store at {s.store.path}", ExitCode.FAILED)
        try:
            with open_read_only(s, retry=True) as conn:
                lines = maintain_module.census_lines(conn, s, stages, clock())
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), ExitCode.FAILED) from None
        for line in lines:
            typer.echo(line)

    app.add_typer(data_app, name="data", rich_help_panel=_PANEL_BY_COMMAND["data"])

    @app.command("backfill-benchmark", rich_help_panel=_PANEL_BY_COMMAND["backfill-benchmark"])
    def backfill_benchmark_(
        symbol: Annotated[str, typer.Argument(help="a configured benchmark, e.g. MTUM")],
        since: Annotated[str, typer.Option(help="first day to fetch, YYYY-MM-DD")],
        cik: Annotated[
            str | None, typer.Option(help="10-digit CIK, to seed a benchmark the store lacks")
        ] = None,
        name: Annotated[str | None, typer.Option(help="security name, to seed it")] = None,
        exchange: Annotated[str | None, typer.Option(help="listing exchange, to seed it")] = None,
    ) -> None:
        """Seed (if missing) and backfill one configured benchmark's bars (#840)."""
        start = _parse_day("--since", since, settings) or date.min
        given = [cik, name, exchange]
        if any(v is not None for v in given) and not all(v is not None for v in given):
            raise _fail("--cik, --name and --exchange go together", USAGE_ERROR)
        seed: BenchmarkSeed | None = None
        if cik is not None and name is not None and exchange is not None:
            try:
                seed = BenchmarkSeed(cik=cik, name=name, exchange=exchange)
            except ValueError as exc:
                raise _input_fail(str(exc), settings) from None
        s = settings()
        if (missing_store := _store_missing(s)) is not None:
            raise missing_store
        missing = _missing_secrets(s, "alpaca")
        if missing:
            raise _fail(
                f"missing required secret(s): {', '.join(missing)}. "
                "Set them in .env (see .env.example).",
                USAGE_ERROR,
            )
        prices = price_source(s) if price_source else StorePriceSource(s, clock=clock)
        try:
            result = backfill_benchmark(
                s, prices=prices, symbol=symbol, since=start, seed=seed, clock=clock
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except ValueError as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), USAGE_ERROR) from None
        state = "seeded" if result.seeded else "already in the store"
        if not result.seeded and seed is not None:
            state += "; --cik, --name and --exchange not used"
        typer.echo(f"{result.symbol}: {result.security_id} {state}")
        _print_result(IngestResult(result.runs))
        raise typer.Exit(result.exit_code)

    @app.command("repair-resolution", rich_help_panel=_PANEL_BY_COMMAND["repair-resolution"])
    def repair_resolution_(
        dry_run: Annotated[
            bool, typer.Option(help="count what would be deleted and change nothing")
        ] = False,
        expect_bar_rows: Annotated[
            int | None, typer.Option(help="the dry run's bar row count (required to delete)")
        ] = None,
        expect_action_rows: Annotated[
            int | None, typer.Option(help="the dry run's action row count (required to delete)")
        ] = None,
        release: Annotated[
            str | None, typer.Option(help="the open data release (required to delete)")
        ] = None,
        allow_orphans: Annotated[
            int | None,
            typer.Option(
                help="the owner's exact count of bar keys no id receives (#3265); "
                "refused unless it equals the dry run's orphan count"
            ),
        ] = None,
        security: Annotated[
            list[str] | None,
            typer.Option(
                "--security",
                help="judge only this security id's keys (repeatable, #3541); "
                "a real run takes the same ids as its dry run",
            ),
        ] = None,
    ) -> None:
        """Delete Alpaca bars and actions the resolver no longer assigns to their security."""
        if dry_run and allow_orphans is not None:
            raise _fail(
                "--allow-orphans is checked only by a real run: drop it with --dry-run",
                USAGE_ERROR,
            )
        if allow_orphans is not None and allow_orphans < 0:
            raise _fail("--allow-orphans must be 0 or more", USAGE_ERROR)
        expect = _repair_expect(dry_run, expect_bar_rows, expect_action_rows, release)
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            result = repair_resolution(
                s,
                clock=clock,
                dry_run=dry_run,
                expect=expect,
                release=release,
                allow_orphans=allow_orphans,
                securities=security or None,
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except RepairRefused as exc:
            raise _fail(_scrubbed(f"repair refused: {exc}", s), ExitCode.FAILED) from None
        typer.echo(result.summary())
        for line in result.lines():
            typer.echo(line)

    @app.command("repair-bars", rich_help_panel=_PANEL_BY_COMMAND["repair-bars"])
    def repair_bars(
        security: Annotated[str, typer.Option(help="the security id whose bars to delete")],
        from_: Annotated[str, typer.Option("--from", help="the first session to delete")],
        to: Annotated[str, typer.Option(help="the last session to delete")],
        release: Annotated[str, typer.Option(help="the open data release (checked on a real run)")],
        dry_run: Annotated[
            bool, typer.Option(help="count what would be deleted and change nothing")
        ] = False,
        expect_bar_rows: Annotated[
            int | None, typer.Option(help="the dry run's bar row count (required to delete)")
        ] = None,
        expect_action_rows: Annotated[
            int | None, typer.Option(help="the dry run's action row count (required to delete)")
        ] = None,
    ) -> None:
        """Delete one security's Alpaca bars and actions, every revision, on a session range."""
        first = _parse_day("--from", from_, settings)
        last = _parse_day("--to", to, settings)
        assert first is not None and last is not None
        expect = _repair_expect(dry_run, expect_bar_rows, expect_action_rows, release)
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            result = delete_bars(
                s,
                security_id=security,
                sessions_from=first,
                sessions_to=last,
                clock=clock,
                dry_run=dry_run,
                expect=expect,
                release=release,
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except RepairRefused as exc:
            raise _fail(_scrubbed(f"repair refused: {exc}", s), ExitCode.FAILED) from None
        except ValueError as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), USAGE_ERROR) from None
        typer.echo(result.summary())
        for line in result.lines():
            typer.echo(line)

    panel = _PANEL_BY_COMMAND["recheck-form4-multi-owner"]

    @app.command("recheck-form4-multi-owner", rich_help_panel=panel)
    def recheck_form4_multi_owner_command(
        output: Annotated[Path | None, typer.Option(help="JSON manifest path")] = None,
        max_requests: Annotated[
            int | None, typer.Option(help="request budget, required for recheck")
        ] = None,
        from_quarter: Annotated[
            str | None, typer.Option(help="first filing quarter, YYYYqN")
        ] = None,
        to_quarter: Annotated[str | None, typer.Option(help="last filing quarter, YYYYqN")] = None,
        resume_file: Annotated[
            Path | None, typer.Option("--resume", help="partial manifest to resume")
        ] = None,
        count_only: Annotated[bool, typer.Option(help="estimate without SEC requests")] = False,
    ) -> None:
        """Count or recheck stored bulk multi-owner Form 4 filings against SEC XML."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            counts = count_form4_multi_owner(s, from_quarter=from_quarter, to_quarter=to_quarter)
            total = sum(counts.values())
            if count_only:
                for quarter, count in counts.items():
                    typer.echo(f"{quarter}: {count} accessions, at least {2 * count} requests")
                typer.echo(
                    f"total: {total} accessions, at least {2 * total} requests; "
                    "allow headroom for retries"
                )
                return
            if output is None or max_requests is None:
                raise _fail("--output and --max-requests are required", USAGE_ERROR)
            summary = recheck_form4_multi_owner(
                s,
                output,
                max_requests=max_requests,
                from_quarter=from_quarter,
                to_quarter=to_quarter,
                resume=resume_file,
                client=edgar_client,
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except RequestBudgetStopped:
            assert output is not None
            raise _fail(
                f"request budget reached; partial manifest kept at {output}; "
                f"re-run with --resume {output}",
                ExitCode.FAILED,
            ) from None
        except (MultiOwnerRepairRefused, OSError, ValueError) as exc:
            raise _fail(_scrubbed(f"recheck refused: {exc}", s), ExitCode.FAILED) from None
        digest = form4_multi_owner_manifest_digest(output)
        typer.echo(f"manifest: {output}; sha256 {digest}")
        typer.echo(f"summary: {output.with_suffix('.summary.json')}; {summary['counts']}")
        typer.echo(f"XML cache: {summary['cache_dir']}/form4_multi_owner")

    panel = _PANEL_BY_COMMAND["repair-form4-multi-owner"]

    @app.command("repair-form4-multi-owner", rich_help_panel=panel)
    def repair_form4_multi_owner_command(
        manifest: Annotated[Path, typer.Option(help="reviewed XML recheck manifest")],
        release: Annotated[str, typer.Option(help="the open data release")],
        expect_rows: Annotated[int, typer.Option(help="expected changed-row count")],
        dry_run: Annotated[bool, typer.Option(help="count changes without writing")] = False,
    ) -> None:
        """Apply only the XML-confirmed role changes under an open release."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            count = apply_form4_multi_owner_repair(
                s, manifest, release, expect_rows, dry_run=dry_run, clock=clock
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except (MultiOwnerRepairRefused, ValueError) as exc:
            raise _fail(_scrubbed(f"repair refused: {exc}", s), ExitCode.FAILED) from None
        typer.echo(f"form4 multi-owner: {count} rows {'would change' if dry_run else 'changed'}")

    @app.command("repair-form4-roles", rich_help_panel=_PANEL_BY_COMMAND["repair-form4-roles"])
    def repair_form4_roles_command(
        manifest: Annotated[Path, typer.Option(help="reviewed JSON manifest")],
        release: Annotated[str, typer.Option(help="the open data release")],
        expect_rows: Annotated[int, typer.Option(help="the dry run's changed-row count")],
        dry_run: Annotated[bool, typer.Option(help="count changes without writing")] = False,
    ) -> None:
        """Repair bulk Form 4 roles against the cached zip and a reviewed manifest."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            count = apply_form4_roles_repair(
                s, manifest, release, expect_rows, dry_run=dry_run, clock=clock
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except RoleRepairRefused as exc:
            raise _fail(_scrubbed(f"repair refused: {exc}", s), ExitCode.FAILED) from None
        typer.echo(f"form4 roles: {count} rows {'would change' if dry_run else 'changed'}")

    panel = _PANEL_BY_COMMAND["build-form4-roles-manifest"]

    @app.command("build-form4-roles-manifest", rich_help_panel=panel)
    def build_form4_roles_manifest_command(
        zip_dir: Annotated[Path, typer.Option(help="directory of cached *_form345.zip files")],
        output: Annotated[Path, typer.Option(help="reviewable JSON manifest path")],
    ) -> None:
        """Build a role repair manifest from the store and cached SEC zips."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            count = build_form4_roles_manifest(s, sorted(zip_dir.glob("*_form345.zip")), output)
        except (StoreLockedError, ValueError, OSError) as exc:
            raise _fail(_scrubbed(f"manifest refused: {exc}", s), ExitCode.FAILED) from None
        typer.echo(f"form4 roles manifest: {count} rows")

    @app.command("repair-form4-titles", rich_help_panel=_PANEL_BY_COMMAND["repair-form4-titles"])
    def repair_form4_titles_command(
        manifest: Annotated[Path, typer.Option(help="reviewed JSON manifest")],
        release: Annotated[str, typer.Option(help="the open data release")],
        expect_rows: Annotated[int, typer.Option(help="the dry run's changed-row count")],
        dry_run: Annotated[bool, typer.Option(help="count changes without writing")] = False,
    ) -> None:
        """Repair CSV-quoted bulk Form 4 titles against a reviewed manifest."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            count = apply_form4_titles_repair(
                s, manifest, release, expect_rows, dry_run=dry_run, clock=clock
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except TitleRepairRefused as exc:
            raise _fail(_scrubbed(f"repair refused: {exc}", s), ExitCode.FAILED) from None
        typer.echo(f"form4 titles: {count} rows {'would change' if dry_run else 'changed'}")

    panel = _PANEL_BY_COMMAND["build-form4-titles-manifest"]

    @app.command("build-form4-titles-manifest", rich_help_panel=panel)
    def build_form4_titles_manifest_command(
        output: Annotated[Path, typer.Option(help="reviewable JSON manifest path")],
        zip_dir: Annotated[
            Path | None, typer.Option(help="directory of cached *_form345.zip files")
        ] = None,
    ) -> None:
        """Build a title repair manifest from the store and cached SEC zips."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            cache_dir = zip_dir if zip_dir is not None else Path(s.edgar.cache_dir) / "insider"
            count = build_form4_titles_manifest(s, sorted(cache_dir.glob("*_form345.zip")), output)
        except (StoreLockedError, ValueError, OSError) as exc:
            raise _fail(_scrubbed(f"manifest refused: {exc}", s), ExitCode.FAILED) from None
        digest = form4_titles_manifest_sha256(output)
        typer.echo(f"form4 titles manifest: {count} rows; sha256 {digest}")

    @app.command("repair-dividends", rich_help_panel=_PANEL_BY_COMMAND["repair-dividends"])
    def repair_dividends(
        release: Annotated[str, typer.Option(help="the open data release (checked on a real run)")],
        to: Annotated[
            str | None,
            typer.Option(help="the last ex-date to repair; later entries are deferred"),
        ] = None,
        dry_run: Annotated[
            bool, typer.Option(help="count what would be deleted and change nothing")
        ] = False,
        expect_action_rows: Annotated[
            int | None, typer.Option(help="the dry run's action row count (required to delete)")
        ] = None,
    ) -> None:
        """Delete the reviewed list's duplicate cash dividend rows (#1613)."""
        last = _parse_day("--to", to, settings)
        expect: int | None = None
        if not dry_run:
            if expect_action_rows is None:
                raise _fail(
                    "run --dry-run first, then pass its count as --expect-action-rows",
                    USAGE_ERROR,
                )
            if _blank_text(release):
                raise _fail(
                    "a repair writes only inside a data release: pass --release <name>",
                    USAGE_ERROR,
                )
            expect = expect_action_rows
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            result = retract_dividends(
                s, to=last, clock=clock, dry_run=dry_run, expect=expect, release=release
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except RepairRefused as exc:
            raise _fail(_scrubbed(f"repair refused: {exc}", s), ExitCode.FAILED) from None
        except ValueError as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), USAGE_ERROR) from None
        typer.echo(result.summary())
        for line in result.lines():
            typer.echo(line)
        for line in result.stale:
            typer.echo(line)
        if result.stale:
            raise _fail(
                f"{len(result.stale)} stale list entries: re-review them before a real run",
                ExitCode.FAILED,
            )

    @app.command("refetch-actions", rich_help_panel=_PANEL_BY_COMMAND["refetch-actions"])
    def refetch_actions_cmd(
        since: Annotated[str, typer.Option(help="first month's first day, YYYY-MM-DD")],
        through: Annotated[str, typer.Option(help="last ex-date to cover, YYYY-MM-DD")],
        release: Annotated[str, typer.Option(help="the open data release (checked on a real run)")],
        security: Annotated[
            list[str] | None,
            typer.Option(help="only this security_id (repeatable, or ID,ID)"),
        ] = None,
        dry_run: Annotated[
            bool, typer.Option(help="fetch and count, then roll every write back")
        ] = False,
        span: Annotated[
            bool,
            typer.Option(
                help="one request over the whole range for the --security ids, asking "
                "every process date up to today (#3074)"
            ),
        ] = False,
        allow_collision: Annotated[
            list[str] | None,
            typer.Option(
                help="SECURITY:YYYY-MM-DD (repeatable, or A,B): write the collision rows "
                "of this security and ex-date, after review (#3246)"
            ),
        ] = None,
        skip_collisions: Annotated[
            bool,
            typer.Option(
                help="leave every collision no --allow-collision or distinct group covers "
                "unwritten (stored row kept), write the rest, and list each skip (#3484)"
            ),
        ] = False,
    ) -> None:
        """Ask Alpaca again for the splits and dividends of committed months (#3054),
        or, with --span, of named securities over the whole range at once (#3074)."""
        start = _parse_day("--since", since, settings)
        last = _parse_day("--through", through, settings)
        assert start is not None and last is not None
        if last < start:
            raise _fail("--through must be on or after --since", USAGE_ERROR)
        if _blank_text(release):
            raise _fail(
                "a refetch writes only inside a data release: pass --release <name>",
                USAGE_ERROR,
            )
        parts = {part.strip() for item in security or () for part in item.split(",")}
        named = sorted(parts - {""}) or None
        if span and named is None:
            raise _fail(
                "a span needs --security: it asks the whole history in one request",
                USAGE_ERROR,
            )
        allowed: list[tuple[str, date]] = []
        for item in allow_collision or ():
            for entry in (e.strip() for e in item.split(",")):
                sid, _, day = entry.rpartition(":")
                try:
                    allowed.append((sid, date.fromisoformat(day)))
                except ValueError:
                    sid = ""
                if not sid:
                    raise _fail(
                        f"--allow-collision {entry!r} is not SECURITY:YYYY-MM-DD", USAGE_ERROR
                    )
        s = settings()
        if (missing_store := _store_missing(s)) is not None:
            raise missing_store
        if missing := _missing_secrets(s, "alpaca"):
            raise _fail(
                f"missing required secret(s): {', '.join(missing)}. "
                "Set them in .env (see .env.example).",
                USAGE_ERROR,
            )
        # #3074: a span asks every process date up to today, so a record Alpaca
        # processed long after its ex-date is in the answer.
        today = clock().astimezone(_NEW_YORK).date()
        asked = span_settings(s, through=last, today=today) if span else s
        prices = price_source(asked) if price_source else StorePriceSource(asked, clock=clock)
        try:
            result = refetch_actions(
                s,
                prices=prices,
                since=start,
                through=last,
                release=release,
                clock=clock,
                dry_run=dry_run,
                securities=named,
                span=span,
                allow_collisions=allowed,
                skip_collisions=skip_collisions,
            )
        except ValueError as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), USAGE_ERROR) from None
        for run in result.runs:
            typer.echo(f"{run.status} {run.chunk_cursor}: {run.message}")
        for line in result.rows:
            typer.echo(f"  {'would write' if result.dry_run else 'wrote'} {line}")
        for line in result.refused:
            typer.echo(f"  refused {line}")
        for line in result.skipped:
            typer.echo(f"  {'would skip' if result.dry_run else 'skipped'} {line}")
        typer.echo(result.summary())
        raise typer.Exit(ExitCode.OK if result.ok else ExitCode.FAILED)

    panel = _PANEL_BY_COMMAND["repair-spinoff-splits"]

    @app.command("repair-spinoff-splits", rich_help_panel=panel)
    def repair_spinoff_splits(
        release: Annotated[str, typer.Option(help="the open data release (checked on a real run)")],
        dry_run: Annotated[
            bool, typer.Option(help="count what would be deleted and change nothing")
        ] = False,
        expect_action_rows: Annotated[
            int | None, typer.Option(help="the dry run's action row count (required to delete)")
        ] = None,
    ) -> None:
        """Delete the reviewed list's split rows that are spin-offs (#3058)."""
        expect: int | None = None
        if not dry_run:
            if expect_action_rows is None:
                raise _fail(
                    "run --dry-run first, then pass its count as --expect-action-rows",
                    USAGE_ERROR,
                )
            if _blank_text(release):
                raise _fail(
                    "a repair writes only inside a data release: pass --release <name>",
                    USAGE_ERROR,
                )
            expect = expect_action_rows
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            result = retract_spinoff_splits(
                s, clock=clock, dry_run=dry_run, expect=expect, release=release
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except RepairRefused as exc:
            raise _fail(_scrubbed(f"repair refused: {exc}", s), ExitCode.FAILED) from None
        except ValueError as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), USAGE_ERROR) from None
        typer.echo(result.summary())
        for line in result.lines():
            typer.echo(line)
        for line in result.stale:
            typer.echo(line)
        if result.stale:
            raise _fail(
                f"{len(result.stale)} stale list entries: re-review them before a real run",
                ExitCode.FAILED,
            )

    @app.command("spinoff-backfill", rich_help_panel=_PANEL_BY_COMMAND["spinoff-backfill"])
    def spinoff_backfill(
        since: Annotated[str, typer.Option(help="first month's day, YYYY-MM-DD")],
        release: Annotated[
            str | None, typer.Option(help="the open data release (required to write)")
        ] = None,
        through: Annotated[
            str | None,
            typer.Option(help="last day, YYYY-MM-DD (default: the day before the floor)"),
        ] = None,
        dry_run: Annotated[
            bool, typer.Option(help="fetch and count each month, write nothing")
        ] = False,
    ) -> None:
        """Ask Alpaca for spin-offs per symbol before the actions floor (#3058)."""
        start = _parse_day("--since", since, settings)
        last = _parse_day("--through", through, settings)
        assert start is not None
        if not dry_run and _blank_text(release):
            raise _fail(
                "a spin-off backfill writes only inside a data release: pass --release <name>",
                USAGE_ERROR,
            )
        s = _writer_settings(settings())
        if (missing := _store_missing(s)) is not None:
            raise missing
        if (refusal := ingest_floor_refusal(s)) is not None:
            raise _fail(refusal, ExitCode.FAILED)
        if secrets := _missing_secrets(s, "alpaca"):
            raise _fail(
                f"missing required secret(s): {', '.join(secrets)}. "
                "Set them in .env (see .env.example).",
                USAGE_ERROR,
            )
        try:
            result = ingest_spinoff_backfill(
                s, since=start, through=last, release=release, clock=clock, dry_run=dry_run
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except (TypeError, ValueError) as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), USAGE_ERROR) from None
        _print_result(result)
        raise typer.Exit(result.exit_code)

    panel = _PANEL_BY_COMMAND["repair-rename-listings"]

    @app.command("repair-rename-listings", rich_help_panel=panel)
    def repair_rename_listings_cmd(
        release: Annotated[str, typer.Option(help="the open data release (checked on a real run)")],
        dry_run: Annotated[bool, typer.Option(help="list the rows and change nothing")] = False,
        expect_rows: Annotated[
            int | None, typer.Option(help="the dry run's row count (required to write)")
        ] = None,
    ) -> None:
        """Add the new-ticker listing rows the stored name changes imply (#3057)."""
        if not dry_run:
            if expect_rows is None:
                raise _fail(
                    "run --dry-run first, then pass its count as --expect-rows", USAGE_ERROR
                )
            if _blank_text(release):
                raise _fail(
                    "a repair writes only inside a data release: pass --release <name>",
                    USAGE_ERROR,
                )
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            result = repair_rename_listings(
                s, clock=clock, dry_run=dry_run, expect=expect_rows, release=release
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except RepairRefused as exc:
            raise _fail(_scrubbed(f"repair refused: {exc}", s), ExitCode.FAILED) from None
        except ValueError as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), USAGE_ERROR) from None
        typer.echo(result.summary())
        for line in result.lines():
            typer.echo(line)

    @app.command("repair-restore", rich_help_panel=_PANEL_BY_COMMAND["repair-restore"])
    def repair_restore_cmd(
        release: Annotated[str, typer.Option(help="the open data release (its own, a new one)")],
        from_release: Annotated[
            str | None, typer.Option(help="restore every unrestored row this release retracted")
        ] = None,
        table: Annotated[
            str | None, typer.Option(help="with --key: restore one logical key of this table")
        ] = None,
        key: Annotated[
            list[str] | None,
            typer.Option(help="one logical-key field, repeated in the table's key order"),
        ] = None,
        dry_run: Annotated[
            bool, typer.Option(help="list the rows, check every refusal and change nothing")
        ] = False,
        expect_rows: Annotated[
            int | None, typer.Option(help="the dry run's row count (required to write)")
        ] = None,
    ) -> None:
        """Put retracted rows back, row by row or by release (ADR 0029, T391)."""
        if _blank_text(release):
            raise _fail(
                "a restore writes only inside a data release: pass --release <name>", USAGE_ERROR
            )
        if not dry_run and expect_rows is None:
            raise _fail("run --dry-run first, then pass its count as --expect-rows", USAGE_ERROR)
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            result = repair_restore(
                s,
                release=release,
                from_release=from_release,
                table=table,
                key=tuple(key) if key else None,
                expect=expect_rows,
                dry_run=dry_run,
                clock=clock,
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except RepairRefused as exc:
            raise _fail(_scrubbed(f"repair refused: {exc}", s), ExitCode.FAILED) from None
        except ValueError as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), USAGE_ERROR) from None
        typer.echo(result.summary())
        for line in result.lines():
            typer.echo(line)
        if not dry_run:
            typer.echo(f"now close the release: {result.close_command()}")

    @app.command("spinoff-allocation", rich_help_panel=_PANEL_BY_COMMAND["spinoff-allocation"])
    def spinoff_allocation(
        parent: Annotated[str, typer.Option(help="parent security_id")],
        child: Annotated[str, typer.Option(help="child security_id")],
        ex_date: Annotated[str, typer.Option(help="spin-off ex-date YYYY-MM-DD")],
        fraction: Annotated[str, typer.Option(help="Form 8937 basis fraction [0, 1]")],
    ) -> None:
        """Record an owner-read Form 8937 fraction at the current UTC clock."""
        try:
            value = float(fraction)
        except ValueError:
            raise _fail("fraction must be numeric and in [0, 1]", USAGE_ERROR) from None
        if not 0 <= value <= 1:
            raise _fail("fraction must be numeric and in [0, 1]", USAGE_ERROR)
        try:
            ex_session = date.fromisoformat(ex_date)
        except ValueError:
            raise _fail("ex-date must be YYYY-MM-DD", USAGE_ERROR) from None
        parent, child = parent.strip(), child.strip()
        if not parent or not child or parent == child:
            raise _fail("parent and child must be distinct security IDs", USAGE_ERROR)
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                stamp = ensure_tz_aware_utc(clock(), field_name="clock")
                action = conn.execute(
                    "SELECT ex_date, cancelled FROM corporate_actions "
                    "WHERE security_id = ? AND source_action_id = ? AND action_type = 'spinoff' "
                    "AND known_at <= ? ORDER BY known_at DESC LIMIT 1",
                    [child, parent, stamp],
                ).fetchone()
                if action is None or action[0] != ex_session or action[1]:
                    raise _fail("no live spin-off matches parent, child, and ex-date", USAGE_ERROR)
                duplicate = conn.execute(
                    "SELECT 1 FROM spinoff_allocations WHERE parent_security_id = ? "
                    "AND child_security_id = ? AND ex_date = ? AND known_at = ?",
                    [parent, child, ex_session, stamp],
                ).fetchone()
                if duplicate is not None:
                    raise _fail("allocation already recorded at this UTC clock", USAGE_ERROR)
                conn.execute(
                    "INSERT INTO spinoff_allocations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [parent, child, ex_session, value, stamp, stamp, "owner", "owner"],
                )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        typer.echo(
            f"spinoff allocation {parent} -> {child} {ex_date}: {value:g} at {stamp.isoformat()}"
        )

    @app.command("action-retract", rich_help_panel=_PANEL_BY_COMMAND["action-retract"])
    def action_retract_(
        security: Annotated[str, typer.Option(help="the action's security_id")],
        action_id: Annotated[
            str, typer.Option(help="the source's action id (a spin-off's: its parent)")
        ],
        reason: Annotated[
            str | None, typer.Option(help="why it is withdrawn or reinstated (required)")
        ] = None,
        reinstate: Annotated[bool, typer.Option(help="make a withdrawn action live again")] = False,
        dry_run: Annotated[
            bool, typer.Option(help="show the latest revision and change nothing")
        ] = False,
        expect_known_at: Annotated[
            str | None,
            typer.Option(help="the dry run's latest known_at (required to write)"),
        ] = None,
    ) -> None:
        """Withdraw a corporate action the source withdrew, from now on (#2092)."""
        if _blank_text(reason):
            raise _fail("pass --reason: why the action is withdrawn or reinstated", USAGE_ERROR)
        assert reason is not None
        expected: datetime | None = None
        if dry_run and expect_known_at is not None:
            raise _fail("--dry-run and --expect-known-at are exclusive: pass one", USAGE_ERROR)
        if not dry_run:
            if expect_known_at is None:
                raise _fail(
                    "run --dry-run first, then pass its latest known_at as --expect-known-at",
                    USAGE_ERROR,
                )
            try:
                expected = datetime.fromisoformat(expect_known_at)
            except ValueError:
                raise _input_fail(
                    f"--expect-known-at {expect_known_at!r} is not an ISO datetime", settings
                ) from None
            if expected.tzinfo is None:
                raise _input_fail(
                    f"--expect-known-at {expect_known_at!r} has no UTC offset", settings
                )
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            result = retract_action(
                s,
                security_id=security,
                source_action_id=action_id,
                reason=reason,
                reinstate=reinstate,
                clock=clock,
                dry_run=dry_run,
                expect_known_at=expected,
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except RepairRefused as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), ExitCode.FAILED) from None
        except ValueError as exc:
            raise _fail(_scrubbed(f"refused: {exc}", s), USAGE_ERROR) from None
        typer.echo(result.summary())
        if dry_run:
            flag = " --reinstate" if reinstate else ""
            typer.echo(
                f"to write it: action-retract --security {security} --action-id {action_id}"
                f"{flag} --reason ... --expect-known-at {result.latest_known_at.isoformat()}"
            )

    @app.command("delete-master-rows", rich_help_panel=_PANEL_BY_COMMAND["delete-master-rows"])
    def delete_master_rows_(
        manifest: Annotated[
            Path, typer.Option(help="the reviewed manifest CSV (repair.MASTER_MANIFEST_COLUMNS)")
        ],
        release: Annotated[
            str, typer.Option(help="the data release (open, on a real run); always required")
        ],
        dry_run: Annotated[
            bool, typer.Option(help="check and list the rows and change nothing")
        ] = False,
    ) -> None:
        """Retract a reviewed manifest's never-true listings and delistings rows (#1682)."""
        if _blank_text(release):
            raise _fail(
                "a master-row delete names its data release: pass --release <name>", USAGE_ERROR
            )
        try:
            rows = read_master_manifest(manifest)
        except OSError as exc:
            raise _input_fail(f"cannot read the manifest: {exc}", settings) from None
        except ValueError as exc:
            raise _input_fail(f"refused: {exc}", settings) from None
        if not rows:
            raise _fail(f"refused: {manifest.name} lists no rows", USAGE_ERROR)
        s = settings()
        if (missing_store := _store_missing(s)) is not None:
            raise missing_store
        missing = _missing_secrets(s, "edgar")
        if missing:
            raise _fail(
                f"missing required secret(s): {', '.join(missing)}. "
                "Set them in .env (see .env.example).",
                USAGE_ERROR,
            )
        try:
            with _read(s) if dry_run else open_for_write(s) as conn:
                result = delete_master_rows(
                    conn,
                    rows,
                    release,
                    dry_run=dry_run,
                    headers=_filing_headers(s, edgar_client),
                    clock=clock,
                )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except RepairRefused as exc:
            raise _fail(f"repair refused: {_scrubbed(str(exc), s)}", ExitCode.FAILED) from None
        except ValueError as exc:
            raise _fail(f"refused: {_scrubbed(str(exc), s)}", USAGE_ERROR) from None
        except (RuntimeError, httpx.HTTPError) as exc:
            raise _fail(
                f"nothing deleted (rolled back): {_scrubbed(str(exc), s)}", ExitCode.FAILED
            ) from None
        typer.echo(result.summary())
        for line in result.found:
            typer.echo(line)
        if result.refused:
            typer.echo("refused:")
            for line in result.refused:
                typer.echo(_scrubbed(line, s))
            raise _fail(
                f"{len(result.refused)} manifest rows refused: fix the manifest", ExitCode.FAILED
            )

    @app.command("master-retract", rich_help_panel=_PANEL_BY_COMMAND["master-retract"])
    def master_retract_(
        apply: Annotated[
            bool, typer.Option("--apply", help="retract the rows (default: dry run)")
        ] = False,
        expect_rows: Annotated[
            int | None, typer.Option(help="the dry run's row count (required with --apply)")
        ] = None,
        expect_digest: Annotated[
            str | None, typer.Option(help="the dry run's digest (required with --apply)")
        ] = None,
        allow_traded: Annotated[
            bool,
            typer.Option("--allow-traded", help="with --apply: retract rows of traded names"),
        ] = False,
        release: Annotated[
            str | None, typer.Option(help="the open data release (required with --apply)")
        ] = None,
    ) -> None:
        """Retract stored master rows the current rules no longer derive (#859)."""
        expect: tuple[int, str] | None = None
        if apply:
            if expect_rows is None or expect_digest is None:
                raise _fail(
                    "run without --apply first, then pass its count and digest as "
                    "--expect-rows and --expect-digest",
                    USAGE_ERROR,
                )
            if _blank_text(release):
                raise _fail(
                    "--apply writes only inside a data release: pass --release <name>",
                    USAGE_ERROR,
                )
            expect = (expect_rows, expect_digest)
        elif expect_rows is not None or expect_digest is not None or allow_traded:
            raise _fail(
                "--expect-rows, --expect-digest and --allow-traded go with --apply", USAGE_ERROR
            )
        s = settings()
        if (missing_store := _store_missing(s)) is not None:
            raise missing_store
        missing = _missing_secrets(s, "edgar")
        if missing:
            raise _fail(
                f"missing required secret(s): {', '.join(missing)}. "
                "Set them in .env (see .env.example).",
                USAGE_ERROR,
            )
        filings = EdgarFilingSource(s, client=edgar_client, clock=clock, prefer_stored_index=True)
        try:
            result = master_retract(
                s,
                filings=filings,
                clock=clock,
                dry_run=not apply,
                expect=expect,
                allow_traded=allow_traded,
                release=release,
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except RetractRefused as exc:
            raise _fail(f"retract refused: {_scrubbed(str(exc), s)}", ExitCode.FAILED) from None
        finally:
            _close_source(filings)
        typer.echo(result.summary())
        for line in result.lines():
            typer.echo(line)

    @app.command(rich_help_panel=_PANEL_BY_COMMAND["health"])
    def health(
        check: Annotated[
            bool, typer.Option(help="exit non-zero if any integrity or operations rule fails")
        ] = False,
        data_only: Annotated[
            bool,
            typer.Option(
                "--data-only",
                help=(
                    "with --check, gate on the data rules only (a data sitting's gate); the "
                    "operations rules (open_alerts, nightly_not_ok, pick_switch_engaged) "
                    "are still printed"
                ),
            ),
        ] = False,
        jumps_before: Annotated[
            str | None,
            typer.Option(
                help=(
                    "list only price jumps and shares outliers before this day "
                    "(a holdout start), YYYY-MM-DD"
                )
            ),
        ] = None,
        coverage: Annotated[
            bool | None,
            typer.Option(
                "--coverage/--no-coverage",
                help=(
                    "run (or skip) the coverage check against coverage.reference_names "
                    "and the index answer key (one universe read per sample session); "
                    "default: while coverage.check_enabled is on or "
                    "coverage.index_max_missing is set"
                ),
            ),
        ] = None,
    ) -> None:
        """Print the data-health report."""
        cutoff = _parse_day("--jumps-before", jumps_before, settings)
        s = settings()
        if check and coverage is False and s.coverage.computed_by_default:
            raise _fail(
                "--no-coverage cannot be used with --check while coverage.check_enabled is on "
                "or coverage.index_max_missing is set",
                ExitCode.FAILED,
            )
        if (missing := _store_missing(s)) is not None:
            raise missing
        t = ensure_tz_aware_utc(clock(), field_name="clock()")
        try:
            with open_read_only(s) as conn:
                report = health_report(
                    conn, t, s, jumps_before=cutoff, with_coverage_reference=coverage
                )
                ops = ops_health_module.ops_health(conn, t, s)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except (duckdb.CatalogException, duckdb.BinderException) as exc:
            raise _fail(
                _scrubbed(f"the store has no usable schema; run `tradepartner ingest`: {exc}", s),
                ExitCode.FAILED,
            ) from None
        chain_breaks = report.successor_chains.frame.filter(pl.col("price_break")).height
        expected_warnings = (
            (1 if _quarantined(report) > 0 else 0)
            + (1 if report.duplicate_dividends.pending else 0)
            + (1 if report.implausible_form4_dates else 0)
            + len(report.incremental_edgar.warnings)
            + chain_breaks
            + (1 if (disk_warning := low_disk_warning(s)) is not None else 0)
        )
        typer.echo(health_verdict(report, expected_warnings))
        _print_report(report)
        typer.echo("\nOperations (#3940):")
        for line in ops.lines:
            _echo_scrubbed(line, s)
        warnings = 0
        if (count := _quarantined(report)) > 0:
            warnings += 1
            typer.echo(
                f"warning: the last EDGAR run reports {count} quarantined accessions; "
                "they get no further request until their failed_filings.json entries "
                "are cleared",
                err=True,
            )
        if pending := len(report.duplicate_dividends.pending):
            warnings += 1
            typer.echo(
                f"warning: {pending} listed duplicate dividend keys are pending repair "
                "(`tradepartner repair-dividends`); each still counts its payment twice",
                err=True,
            )
        if report.implausible_form4_dates:
            warnings += 1
            typer.echo(
                f"warning: {report.implausible_form4_dates} stored Form 4 transaction dates "
                "fall outside their filing acceptance window; rows remain as filed",
                err=True,
            )
        warnings += len(report.incremental_edgar.warnings)
        for row in report.successor_chains.frame.filter(pl.col("price_break")).iter_rows(
            named=True
        ):
            warnings += 1
            limit = s.master.chain_max_price_ratio
            typer.echo(
                f"warning: chain_price_break: {row['successor_id']} closed x{row['ratio']:.2f} "
                f"against {row['predecessor_id']}'s last close, outside the allowed range "
                f"(master.chain_max_price_ratio {limit:g}, so x{1 / limit:.2f} to x{limit:.2f}); "
                "check the chain before relying on it",
                err=True,
            )
        if disk_warning is not None:
            warnings += 1
            typer.echo(f"warning: {disk_warning}", err=True)
        if check:
            failed = (*report.check_failures, *(() if data_only else ops.failures))
            failures = len(failed)
            if failures:
                typer.echo(f"health check failed: {', '.join(failed)}", err=True)
            typer.echo(
                "health: OK"
                if not failures and not warnings
                else f"health: {failures} failures, {warnings} warnings"
            )
            if failures:
                raise typer.Exit(ExitCode.FAILED)

    @app.command(rich_help_panel=_PANEL_BY_COMMAND["dashboard"])
    def dashboard() -> None:
        """Run the Streamlit dashboard on localhost."""
        argv = [
            sys.executable,
            "-m",
            "streamlit",
            "run",
            str(DASHBOARD_APP),
            "--server.address",
            "localhost",
            "--browser.gatherUsageStats",
            "false",
            *_LOOPBACK_HOST_FLAGS,
            "--client.showErrorDetails",
            "none",
        ]
        raise typer.Exit(launcher(argv))

    @app.command("stale-keys", rich_help_panel=_PANEL_BY_COMMAND["stale-keys"])
    def stale_keys_command() -> None:
        """List reviewed and config entries whose security id left the store (#3387).

        Read-only. Checks dividend_reviews.csv, listing_reviews.csv, spinoff_splits.csv,
        alpaca.accepted_relistings and master.keep_successors; exits 1 on any hit. A kept
        successor superseded by another id on the same listing span is listed too: read
        such hits, and never drop a keep entry without the owner.
        """
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_read_only(s) as conn:
                found = stale_keys_module.stale_keys(
                    conn,
                    settings=s,
                    reading=datetime.now(UTC),
                    accepted_relistings=s.alpaca.accepted_relistings,
                    keep_successors=s.master.keep_successors,
                )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        if not found:
            typer.echo("no stale keys")
            return
        for item in found:
            typer.echo(item.line)
        raise _fail(
            f"{len(found)} stale keys: re-key missing ids; read superseded hits; "
            "never drop a keep entry without the owner",
            ExitCode.FAILED,
        )

    @app.command(rich_help_panel=_PANEL_BY_COMMAND["export"])
    def export(
        out_dir: Annotated[Path, typer.Argument(help="directory for <table>.parquet files")],
    ) -> None:
        """Write every store table to OUT_DIR as Parquet."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_read_only(s) as conn:
                tables = _export(conn, out_dir, s)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        typer.echo(f"exported {len(tables)} tables to {out_dir}")

    @app.command(rich_help_panel=_PANEL_BY_COMMAND["backtest"])
    def backtest(
        hypothesis: Annotated[str, typer.Argument(help="the registered hypothesis slug")],
        start: Annotated[str | None, typer.Option(help="first session, YYYY-MM-DD")] = None,
        end: Annotated[str | None, typer.Option(help="last session, YYYY-MM-DD")] = None,
        spend_holdout: Annotated[
            bool, typer.Option(help="run a window touching the holdout (needs a reason)")
        ] = False,
        holdout_reason: Annotated[str | None, typer.Option(help="why the holdout is spent")] = None,
        holdout_repeat: Annotated[
            bool, typer.Option(help="spend this hypothesis's holdout again")
        ] = False,
        override_gap: Annotated[
            bool, typer.Option(help="run past the survivorship-gap gate (needs a reason)")
        ] = False,
        gap_reason: Annotated[str | None, typer.Option(help="why the gap is accepted")] = None,
        note: Annotated[str | None, typer.Option(help="a note stored with the trial")] = None,
        measured_cost_bps: Annotated[
            float | None,
            typer.Option(
                "--measured-cost-bps",
                help="one more cost level (bps per side) from a paper book's measured "
                "slippage, in-sample only; needs --note naming its source and window",
            ),
        ] = None,
    ) -> None:
        """Run a registered hypothesis as one trial on the store."""
        first, last = _parse_day("--start", start, settings), _parse_day("--end", end, settings)
        if spend_holdout and _blank_text(holdout_reason):
            raise _fail("--spend-holdout needs --holdout-reason", USAGE_ERROR)
        if holdout_reason is not None and not spend_holdout:
            raise _fail("--holdout-reason goes with --spend-holdout", USAGE_ERROR)
        if gap_reason is not None and not override_gap:
            raise _fail("--gap-reason goes with --override-gap", USAGE_ERROR)
        if measured_cost_bps is not None and _blank_text(note):
            raise _fail(
                "--measured-cost-bps needs --note naming the source book(s) and window "
                "(the measured level is a pre-fixed input, not a fitted one)",
                USAGE_ERROR,
            )
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        if s.store.path != get_settings().store.path:
            # run_hypothesis loads its own settings; the result is read back through `s`.
            raise _fail("backtest runs only on the loaded settings' store", USAGE_ERROR)
        try:
            outcome = run_hypothesis(
                hypothesis,
                first,
                last,
                Flags(
                    spend_holdout=spend_holdout,
                    holdout_repeat=holdout_repeat,
                    override_gap=override_gap,
                ),
                reasons=Reasons(holdout_reason=holdout_reason, gap_reason=gap_reason),
                note=note,
                measured_cost_bps=measured_cost_bps,
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except (registry.RegistryError, ValueError) as exc:
            # Raised before a trial is opened (unknown slug, stored parameters that
            # fail their hash, a frozen window that cannot be resolved): a refusal.
            raise _fail(_scrubbed(f"{type(exc).__name__}: {exc}", s), USAGE_ERROR) from None
        except Exception as exc:
            raise _fail(_scrubbed(f"{type(exc).__name__}: {exc}", s), ExitCode.FAILED) from None
        with open_read_only(s) as conn:
            _print_trial(conn, outcome, s)
        if outcome.error:
            typer.echo(_scrubbed(outcome.error, s), err=True)
        raise typer.Exit(STATUS_EXIT[outcome.status])

    panel = _PANEL_BY_COMMAND["hypothesis"]
    hypothesis_app = typer.Typer(no_args_is_help=True, help="Pre-register hypotheses.")
    app.add_typer(hypothesis_app, name="hypothesis", rich_help_panel=panel)

    @hypothesis_app.command("register")
    def hypothesis_register(
        file: Annotated[Path, typer.Argument(help="the hypothesis file (docs/hypotheses/*.md)")],
        operations_book_of: Annotated[
            str | None,
            typer.Option(
                "--operations-book-of",
                help="register as an operations file of this sweep variant's or "
                "pre-lab hypothesis's slug (a paper book's road, never a promotion); it "
                "may differ only in execution.fill_price and a higher "
                "costs.per_side_bps; needs --reason",
            ),
        ] = None,
        reason: Annotated[
            str | None,
            typer.Option(help="why the operations book exists (with --operations-book-of)"),
        ] = None,
    ) -> None:
        """Register a hypothesis file and print its frozen parameters and their hash."""
        s = settings()
        if (operations_book_of is None) != (reason is None):
            raise _fail("--operations-book-of and --reason go together", USAGE_ERROR)
        if reason is not None and not reason.strip():
            raise _fail("--reason must not be blank", USAGE_ERROR)
        if not file.is_file():
            raise _input_fail(f"no hypothesis file at {file}", settings)
        if (missing := _store_missing(s)) is not None:
            raise missing
        decision_id: int | None = None
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                if operations_book_of is not None and reason is not None:
                    outcome = register_operations_book(
                        conn,
                        file,
                        operations_book_of,
                        reason,
                        registered_by=_REGISTERED_BY,
                        settings=s,
                    )
                    record, decision_id = outcome.registered, outcome.decision_id
                else:
                    record = register(conn, file, registered_by=_REGISTERED_BY, settings=s)
        except LabNotInitialised as exc:
            raise _lab_fail(exc, s) from None
        except (HypothesisFileError, registry.RegistryError) as exc:
            raise _fail(_scrubbed(str(exc), s), USAGE_ERROR) from None
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        if decision_id is not None:
            _echo_scrubbed(
                f"decision {decision_id}: operations_book of {operations_book_of} as "
                f"hypothesis {record.hypothesis_id} (not a promotion; it never spends the "
                "holdout)",
                s,
            )
        typer.echo(
            f"hypothesis {record.hypothesis_id}: {record.slug} ({record.family}), "
            f"in-sample from {record.in_sample_start}, holdout {record.holdout_start} "
            f"to {record.holdout_end}"
        )
        typer.echo(
            f"frozen parameters (stored set sha256 {record.params_sha256}; a key the "
            "stored set lacks shows its table default):"
        )
        values = frozen_values(record)
        for key in sorted(values):
            typer.echo(f"  {key} = {json.dumps(values[key], default=str)}")

    @app.command(rich_help_panel=_PANEL_BY_COMMAND["trials"])
    def trials(
        hypothesis: Annotated[str | None, typer.Option(help="only this slug")] = None,
        include_synthetic: Annotated[bool, typer.Option(help="list synthetic trials too")] = False,
    ) -> None:
        """List trials newest first, with failed, refused and unfinished ones."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_read_only(s) as conn:
                schema.init_schema(conn)  # read-only: checks the version, never migrates
                listed = registry.list_trials(conn, hypothesis, include_synthetic)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.RegistryNotInitialised:
            raise _fail(
                "registry not initialised: register a hypothesis first", ExitCode.FAILED
            ) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        typer.echo("id  hypothesis  kind  window  status  flags  message")
        for t in listed:
            flags = [
                name
                for name, on in (("synthetic", t.synthetic), ("repeat", t.holdout_repeat))
                if on
            ]
            message = _scrubbed(t.message, s).strip() if t.message else ""
            typer.echo(
                f"{t.trial_id}  {t.slug}  {t.kind}  {t.start_session}..{t.end_session}  "
                f"{t.status}  {','.join(flags) or '-'}  {message}"
            )

    @app.command("trial-reproduce", rich_help_panel=_PANEL_BY_COMMAND["trial-reproduce"])
    def trial_reproduce(
        trial_id: Annotated[int, typer.Argument(help="the trial to reproduce")],
        holdout_repeat: Annotated[
            bool, typer.Option(help="replay a holdout trial (it spends no holdout)")
        ] = False,
    ) -> None:
        """Run a registered trial again on a temporary copy of the store, rebuilt as the
        trial saw it (retracted rows put back, later backfills dropped), and compare every
        stored base-level strategy metric. Writes nothing to the store; exits 1 when the
        trial is not reproducible or a metric differs."""
        from tradepartner.store import reproduce

        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            result = reproduce.reproduce_trial(trial_id, settings=s, holdout_repeat=holdout_repeat)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except (reproduce.UnknownTrial, reproduce.HoldoutReplayRefused) as exc:
            raise _fail(_scrubbed(str(exc), s), USAGE_ERROR) from None
        if result.holdout_replay:
            typer.echo("holdout replay: the replay spent no holdout and wrote nothing")
        if result.verdict == "not_reproducible":
            for reason in result.reasons:
                typer.echo(_scrubbed(f"not reproducible: {reason}", s))
            raise typer.Exit(ExitCode.FAILED)
        r = result.restored
        typer.echo(
            f"trial {result.trial_id} ({result.kind}): restored {r.reinserted} retracted "
            f"row(s), removed {r.deleted_unseen} the trial never saw and {r.deleted_after_ingest} "
            f"ingested after it, left out {r.releases_left_out} later release(s)"
        )
        if result.verdict == "differs":
            typer.echo(f"differs: {len(result.differences)} of {result.compared} metrics")
            for line in result.differences:
                typer.echo(f"  {line}")
            raise typer.Exit(ExitCode.FAILED)
        typer.echo(f"reproduced: all {result.compared} base-level strategy metrics are equal")

    decision_app = typer.Typer(no_args_is_help=True, help="Record an owner decision.")
    app.add_typer(decision_app, name="decision", rich_help_panel=_PANEL_BY_COMMAND["decision"])

    @decision_app.command("gap-signoff")
    def gap_signoff(
        trial: Annotated[int, typer.Option(help="the ok trial whose gap is signed off")],
        reason: Annotated[str, typer.Option(help="why the recorded gap is accepted")],
    ) -> None:
        """Sign off a trial's recorded survivorship gap (ADR 0003 rule 8)."""
        if not reason.strip():
            raise _fail("--reason must not be blank", USAGE_ERROR)
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                trial_row = _row(conn, "trials", trial)
                result = _row(conn, "trial_results", trial)
                if trial_row is None:
                    raise _fail(f"trial {trial} does not exist", USAGE_ERROR)
                if result is None or result["status"] != "ok":
                    status = "unfinished" if result is None else result["status"]
                    raise _fail(f"trial {trial} is {status}; only an ok trial", USAGE_ERROR)
                record = registry.get_hypothesis_by_id(conn, int(trial_row["hypothesis_id"]))
                if registry.is_sweep_variant(conn, record.hypothesis_id):
                    raise _fail(
                        f"{record.slug!r} is a sweep variant; promote it before gap signoff",
                        USAGE_ERROR,
                    )
                decision_id = registry.record_decision(
                    conn,
                    kind="gap_signoff",
                    reason=reason,
                    values={
                        "gap_max_count_share": result["gap_max_count_share"],
                        "gap_max_size_share": result["gap_max_size_share"],
                        "count_share_threshold": frozen_values(record)[GAP_THRESHOLD_KEY],
                        "start_session": str(trial_row["start_session"]),
                        "end_session": str(trial_row["end_session"]),
                    },
                    hypothesis_id=record.hypothesis_id,
                    trial_id=trial,
                )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        typer.echo(f"decision {decision_id}: gap_signoff for trial {trial} ({record.slug})")

    release_app = typer.Typer(no_args_is_help=True, help="Record a named data release.")
    decision_app.add_typer(release_app, name="data-release")

    def _backup(path: Path, s: Settings) -> duckdb.DuckDBPyConnection:
        try:
            return registry.open_backup(path, Path(s.store.path))
        except registry.BackupRefused as exc:
            raise _fail(_scrubbed(str(exc), s), USAGE_ERROR) from None

    def _importer(
        group: Sequence[Mapping[str, Any]],
    ) -> Callable[[duckdb.DuckDBPyConnection], list[int]]:
        return lambda conn: registry.import_release(conn, group)

    def _release_write[T](write: Callable[[duckdb.DuckDBPyConnection], T], s: Settings) -> T:
        """Run one release write in its own committed chunk on a migrated store."""
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                return write(conn)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        except registry.ReleaseRefused as exc:
            raise _fail(f"release refused: {_scrubbed(str(exc), s)}", ExitCode.FAILED) from None

    @release_app.command("open")
    def release_open(
        name: Annotated[str, typer.Option(help="the release name (lowercase, digits, hyphens)")],
        backup: Annotated[Path, typer.Option(help="the backup file taken just before")],
        reason: Annotated[str, typer.Option(help="why, and the issue number")],
    ) -> None:
        """Open a release: write its `before` row (runbook steps 3 and 4)."""
        if not reason.strip():
            raise _fail("--reason must not be blank", USAGE_ERROR)
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        copy = _backup(backup, s)
        try:
            decision_id = _release_write(
                lambda conn: registry.open_data_release(
                    conn, copy, name=name, backup_path=str(backup), reason=reason
                ),
                s,
            )
        finally:
            copy.close()
        typer.echo(f"decision {decision_id}: data_release {name} before (open)")

    @release_app.command("close")
    def release_close(
        name: Annotated[str, typer.Option(help="the open release's name")],
        from_: Annotated[str, typer.Option("--from", help="the first session the repair touched")],
        to: Annotated[str, typer.Option(help="the last session the repair touched")],
        reason: Annotated[
            str | None, typer.Option(help="what differs from the plan (default: open's)")
        ] = None,
    ) -> None:
        """Close the open release: write its `after` row with the sessions touched."""
        if reason is not None and not reason.strip():
            raise _fail("--reason must not be blank", USAGE_ERROR)
        first = _parse_day("--from", from_, settings)
        last = _parse_day("--to", to, settings)
        assert first is not None and last is not None
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        decision_id = _release_write(
            lambda conn: registry.close_data_release(
                conn,
                name=name,
                sessions_from=first,
                sessions_to=last,
                reason=reason,
                enforce_coverage=True,
            ),
            s,
        )
        typer.echo(f"decision {decision_id}: data_release {name} after ({first}..{last})")

    def _attach_release_backup(conn: duckdb.DuckDBPyConnection, name: str, s: Settings) -> None:
        """Attach release `name`'s pre-release backup read-only as `bk`."""
        befores = [
            r for r in registry.data_releases(conn) if r.name == name and r.stage == "before"
        ]
        if not befores or befores[0].backup_path is None:
            raise _input_fail(f"no release named {name!r} with a backup", settings)
        backup = Path(befores[0].backup_path)
        _backup(backup, s).close()
        conn.execute(f"ATTACH '{str(backup).replace(chr(39), chr(39) * 2)}' AS bk (READ_ONLY)")

    @release_app.command("coverage")
    def release_coverage_cmd(
        name: Annotated[str, typer.Option(help="the release whose backup to compare")],
        record: Annotated[
            bool,
            typer.Option(
                "--record",
                help="write the verdict against the open release; `close` needs a passing one",
            ),
        ] = False,
    ) -> None:
        """List securities that lost trading days since the release's backup.

        Exits 1 when unmoved loss exceeds either the per-security or store-wide
        configured threshold (#3274, #3280), when a row the release retracted
        has no other id holding an equal bar, or when a bar or dividend has no
        owner (ADR 0029, T393). The check reads only; with `--record` the verdict
        is then written as a coverage record of the open release, which
        `data-release close` requires of a release that changed bars, actions or
        master rows.
        """
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        threshold = s.store.release_max_lost_sessions
        try:
            with open_read_only(s) as conn:
                _attach_release_backup(conn, name, s)
                losses = release_coverage(
                    conn,
                    backup_alias="bk",
                    price_tolerance=s.store.release_move_price_tolerance,
                    price_decimals=s.store.release_move_price_decimals,
                    retraction_release=name,
                    accepted=registry.approved_orphans(conn, name)[1],
                )
                spans = registry.release_retractions(
                    conn,
                    name,
                    price_tolerance=s.store.release_move_price_tolerance,
                    price_decimals=s.store.release_move_price_decimals,
                    backup_alias="bk",
                )
                ownerless = registry.ownerless_rows(conn)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except ReleaseCoverageError as exc:
            raise _fail(_scrubbed(f"ReleaseCoverageError: {exc}", s), ExitCode.FAILED) from None
        except registry.ReleaseRefused as exc:
            raise _fail(f"release refused: {_scrubbed(str(exc), s)}", ExitCode.FAILED) from None
        total = sum(loss.unmoved for loss in losses)
        total_limit = s.store.release_max_total_lost_sessions
        visible = [loss for loss in losses if loss.lost > threshold]
        for loss in losses:
            if loss in visible or (total > total_limit and loss.unmoved > 0):
                typer.echo(format_loss(loss))
        bad = failing(losses, max_lost_sessions=threshold)
        typer.echo(
            f"release {name}: {len(visible)} security(ies) lost more than {threshold} sessions, "
            f"{len(bad)} not moved; {total} total unmoved sessions "
            f"(limit {total_limit})"
        )
        unreceived = [x for x in spans if x.unreceived]
        for span in spans:
            typer.echo(span.describe())
        for table, ids in ownerless.items():
            shown = ",".join(ids[:5]) + (" ..." if len(ids) > 5 else "")
            typer.echo(f"OWNERLESS {table}: {len(ids)} security id(s) with no master row: {shown}")
        typer.echo(
            f"retracted by {name}: {sum(x.count for x in spans)} row(s) in {len(spans)} span(s), "
            f"{len(unreceived)} with sessions no other id holds an equal bar for; "
            f"{sum(len(v) for v in ownerless.values())} ownerless id(s)"
        )
        failed = bool(bad or total > total_limit or unreceived or ownerless)
        if record:
            summary = {
                "lost_unmoved_sessions": total,
                "failing_securities": len(bad),
                "retracted_rows": sum(x.count for x in spans),
                "unreceived_spans": len(unreceived),
                "ownerless_ids": sum(len(v) for v in ownerless.values()),
            }
            decision_id = _release_write(
                lambda conn: registry.record_release_coverage(
                    conn, name=name, passed=not failed, summary=summary
                ),
                s,
            )
            typer.echo(
                f"decision {decision_id}: data_release {name} coverage "
                f"({'failed' if failed else 'passed'})"
            )
        if failed:
            raise typer.Exit(ExitCode.FAILED)

    @release_app.command("accept-unreceived")
    def release_accept_unreceived(
        name: Annotated[str, typer.Option(help="the open release")],
        count: Annotated[
            int | None,
            typer.Option(
                help="the owner's exact count of the printed residual keys; without it the "
                "keys are listed and nothing is written"
            ),
        ] = None,
        security_id: Annotated[
            list[str] | None,
            typer.Option(
                "--security-id",
                help="accept only this retracted id's residual keys (repeatable; default all)",
            ),
        ] = None,
    ) -> None:
        """Accept the open release's residual unreceived retracted bars (#3464).

        After the fill, a retracted bar no other id holds an equal bar for (a
        coverage `NOT RECEIVED` session) may be one no fix can refill: the vendor
        has no bar for the receiver that day. This lists those keys (security id,
        session), or the named ids' only, and their count; with `--count` equal to
        that count it records them on the open release as owner-approved orphans,
        so `coverage` accepts exactly them. Any other count, or none, writes
        nothing and exits 1. Thresholds are unchanged.
        """
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        wanted = set(security_id or [])

        def accept(conn: duckdb.DuckDBPyConnection) -> int | None:
            _attach_release_backup(conn, name, s)
            spans = registry.release_retractions(
                conn,
                name,
                price_tolerance=s.store.release_move_price_tolerance,
                price_decimals=s.store.release_move_price_decimals,
                backup_alias="bk",
            )
            keys = [
                (x.security_id, day)
                for x in spans
                if not wanted or x.security_id in wanted
                for day in x.unreceived
            ]
            for sid, day in keys:
                typer.echo(f"UNRECEIVED {sid} {day.isoformat()}")
            typer.echo(f"release {name}: {len(keys)} residual unreceived key(s)")
            unknown = wanted - {x.security_id for x in spans if x.unreceived}
            if unknown:
                raise registry.ReleaseRefused(
                    f"no unreceived retracted bars for {', '.join(sorted(unknown))}"
                )
            if count is None:
                return None
            if not keys or count != len(keys):
                raise registry.ReleaseRefused(
                    f"{len(keys)} residual unreceived keys and --count is {count}; "
                    f"the owner's exact count is required"
                )
            return registry.record_approved_orphans(
                conn, release=name, allow_orphans=count, keys=keys, source="accept-unreceived"
            )

        decision_id = _release_write(accept, s)
        if decision_id is None:
            typer.echo(f"nothing written: rerun with --count to accept these keys on {name}")
            raise typer.Exit(ExitCode.FAILED)
        typer.echo(
            f"decision {decision_id}: data_release {name} orphans "
            f"(accept-unreceived, count {count})"
        )

    @release_app.command("record")
    def release_record(
        name: Annotated[str, typer.Option(help="the record's name")],
        backup: Annotated[Path, typer.Option(help="the backup that holds the trial's state")],
        trial: Annotated[int, typer.Option(help="the trial whose state the backup holds")],
        reason: Annotated[str, typer.Option(help="why, and the issue number")],
    ) -> None:
        """Record which backup holds the store state a trial read (a closed row)."""
        if not reason.strip():
            raise _fail("--reason must not be blank", USAGE_ERROR)
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing

        def _record(conn: duckdb.DuckDBPyConnection) -> registry.DataRelease:
            decision_id = registry.record_trial_state(
                conn, copy, name=name, backup_path=str(backup), trial_id=trial, reason=reason
            )
            (row,) = [r for r in registry.data_releases(conn) if r.decision_id == decision_id]
            return row

        copy = _backup(backup, s)
        try:
            row = _release_write(_record, s)
        finally:
            copy.close()
        equal = row.values["vintage_equals_trial"]
        runs = len(row.values["repair_runs"])
        typer.echo(
            f"decision {row.decision_id}: data_release {name} record for trial {trial}: "
            f"data_vintage {_fmt(row.data_vintage)} "
            f"{'equals' if equal else 'DIFFERS FROM'} the trial's "
            f"{row.values.get('trial_data_vintage', '-')}; {runs} repair run(s) since the trial"
        )

    @release_app.command("import-file")
    def release_import(
        path: Annotated[Path, typer.Argument(help="the hand-written data/releases.toml")],
    ) -> None:
        """Import the hand-written release record once, one release per transaction."""
        try:
            entries = registry.read_release_file(path)
        except registry.ReleaseFileError as exc:
            raise _input_fail(str(exc), settings) from None
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        groups = _release_write(lambda conn: registry.plan_release_import(conn, entries), s)
        for group in groups:
            ids = _release_write(_importer(group), s)
            stages = ", ".join(str(e["stage"]) for e in group)
            typer.echo(f"{group[0]['name']}: imported {stages} (decisions {ids})")

    @decision_app.command("development-boundary")
    def development_boundary(
        date_: Annotated[str, typer.Option("--date", help="the last development day (YYYY-MM-DD)")],
        reason: Annotated[
            str, typer.Option(help="why, naming every family registered or run under the old one")
        ],
    ) -> None:
        """Set the development boundary: a new row, never an edit (ADR 0016)."""
        if not reason.strip():
            raise _fail("--reason must not be blank", USAGE_ERROR)
        day = _parse_day("--date", date_, settings)
        assert day is not None
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                decision_id = registry.write_development_boundary(conn, boundary=day, reason=reason)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        except registry.BoundaryRefused as exc:
            raise _fail(_scrubbed(f"boundary refused: {exc}", s), ExitCode.FAILED) from None
        typer.echo(f"decision {decision_id}: development_boundary {day}")

    def _shakedown_write(
        kind: registry.DecisionKind, values: Mapping[str, Any], reason: str
    ) -> int:
        """Write one shakedown decision on a migrated store (ADR 0017 part E)."""
        if not reason.strip():
            raise _fail("--reason must not be blank", USAGE_ERROR)
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                return registry.record_decision(conn, kind=kind, reason=reason, values=values)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        except registry.ShakedownRefused as exc:
            raise _fail(_scrubbed(f"shakedown refused: {exc}", s), ExitCode.FAILED) from None
        except ValueError as exc:
            raise _fail(_scrubbed(str(exc), s), USAGE_ERROR) from None

    @decision_app.command("shakedown-span")
    def shakedown_span(
        sessions: Annotated[int, typer.Option(help="N: the sessions the span needs")],
        order_sessions: Annotated[
            int, typer.Option(help="M: the sessions with a live fill it needs (1 to N)")
        ],
        reason: Annotated[
            str, typer.Option(help="why the span opens now; names no live strategy (T163 picks it)")
        ],
    ) -> None:
        """Open (or restart) the shakedown span with its two thresholds (ADR 0017 E)."""
        decision_id = _shakedown_write(
            "shakedown_span",
            {"sessions": sessions, "order_sessions": order_sessions},
            reason,
        )
        typer.echo(
            f"decision {decision_id}: shakedown_span (sessions {sessions}, "
            f"order sessions {order_sessions}); the span starts at the next session"
        )

    @decision_app.command("shakedown-note")
    def shakedown_note(
        alert: Annotated[int, typer.Option(help="the alert id the note explains")],
        reason: Annotated[str, typer.Option(help="what happened and why it is accepted")],
    ) -> None:
        """Note an alert inside the shakedown span (ADR 0017 E.1 and E.7)."""
        decision_id = _shakedown_write("shakedown_note", {"alert_id": alert}, reason)
        typer.echo(f"decision {decision_id}: shakedown_note for alert {alert}")

    sweep_app = typer.Typer(no_args_is_help=True, help="Register, run and judge sweeps.")
    app.add_typer(sweep_app, name="sweep", rich_help_panel=_PANEL_BY_COMMAND["sweep"])

    @sweep_app.command("register")
    def sweep_register(
        file: Annotated[Path, typer.Argument(help="the sweep file (docs/sweeps/*.md)")],
    ) -> None:
        """Register a sweep file: its sweep row, one hypothesis per variant."""
        s = settings()
        if not file.is_file():
            raise _input_fail(f"no sweep file at {file}", settings)
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                registration = lab_sweep.register(conn, file, s, registered_by=_REGISTERED_BY)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        except (LabNotInitialised, *_LAB_REFUSALS) as exc:
            raise _lab_fail(exc, s) from None
        record = registration.sweep
        lines = [
            f"sweep {record.slug} (registration {record.sweep_id}, {record.family}): "
            f"{record.n_variants} variants, in-sample from {record.in_sample_start}, "
            f"holdout {record.holdout_start} to {record.holdout_end}"
            + ("" if registration.created else "; unchanged, nothing written"),
            f"selection statistic {record.selection_statistic}, promote at least "
            f"{record.promote_at_least}, retire below {record.retire_below}",
        ]
        lines += [
            f"  {v.variant_index}: {h.slug} "
            + json.dumps(v.variant_params, sort_keys=True, default=str)
            for v, h in zip(registration.variants, registration.hypotheses, strict=True)
        ]
        _echo_scrubbed("\n".join(lines), s)

    @sweep_app.command("run")
    def sweep_run(
        slug: Annotated[str, typer.Argument(help="the registered sweep slug")],
        time_budget_minutes: Annotated[
            float | None,
            typer.Option(help="stop at a read-group boundary after this many minutes"),
        ] = None,
        rerun: Annotated[
            bool, typer.Option(help="rerun every variant of a complete sweep")
        ] = False,
        note: Annotated[str | None, typer.Option(help="a note stored with the run")] = None,
    ) -> None:
        """Run a sweep's planned variants as trials on the store."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        if s.store.path != get_settings().store.path:
            # run_sweep loads its own settings; the result is read back through `s`.
            raise _fail("sweep run runs only on the loaded settings' store", USAGE_ERROR)
        if time_budget_minutes is not None and not time_budget_minutes > 0:
            raise _fail("--time-budget-minutes must be positive", USAGE_ERROR)
        try:
            with open_read_only(s) as conn:
                schema.init_schema(conn)  # read-only: checks the version, never migrates
                lab_schema.require_lab(conn)
                if lab_registry.sweep_by_slug(conn, slug) is None:
                    raise ValueError(f"no sweep is registered as {slug!r}")
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        except (LabNotInitialised, schema.RegistryNotInitialised, *_LAB_REFUSALS) as exc:
            raise _lab_fail(exc, s) from None
        try:
            outcome = lab.run_sweep(
                slug,
                time_budget_minutes=time_budget_minutes,
                rerun=rerun,
                note=note,
                clock=sweep_clock,
            )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except (LabNotInitialised, *_SWEEP_RUN_REFUSALS) as exc:
            raise _lab_fail(exc, s) from None
        except Exception as exc:
            # Raised after the run opened: its rows so far stay recorded (the run's
            # row is closed incomplete), so this is a failure, not a refusal.
            message = f"sweep run failed (rows written so far stay recorded): {_describe(exc)}"
            raise _fail(_scrubbed(message, s), ExitCode.FAILED) from None
        with open_read_only(s) as conn:
            _echo_scrubbed(_sweep_run_text(outcome, conn), s)
        for error in dict.fromkeys(e.strip() for e in outcome.errors.values()):
            typer.echo(_scrubbed(error, s), err=True)
        raise typer.Exit(ExitCode.OK if outcome.n_failed == 0 else ExitCode.FAILED)

    @sweep_app.command("status")
    def sweep_status(
        slug: Annotated[
            str | None, typer.Argument(help="one sweep slug; every sweep if none")
        ] = None,
    ) -> None:
        """Every sweep's state, or one sweep's stale, terminal-failed and unrun variants."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_read_only(s) as conn:
                schema.init_schema(conn)  # read-only: checks the version, never migrates
                text = _sweep_status_text(conn, slug)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        except (LabNotInitialised, schema.RegistryNotInitialised, *_LAB_REFUSALS) as exc:
            raise _lab_fail(exc, s) from None
        _echo_scrubbed(text, s)

    @sweep_app.command("report")
    def sweep_report_(
        slug: Annotated[str, typer.Argument(help="the registered sweep slug")],
    ) -> None:
        """The sweep's report: every variant, the distribution, the verdicts."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_read_only(s) as conn:
                schema.init_schema(conn)  # read-only: checks the version, never migrates
                text = sweep_report.format_report(sweep_report.sweep_report(conn, slug))
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        except (LabNotInitialised, schema.RegistryNotInitialised, *_LAB_REFUSALS) as exc:
            raise _lab_fail(exc, s) from None
        _echo_scrubbed(text, s)

    @sweep_app.command("promote")
    def sweep_promote(
        slug: Annotated[str, typer.Argument(help="the complete sweep's slug")],
        file: Annotated[Path, typer.Option(help="the argmax's hypothesis file")],
        reason: Annotated[str, typer.Option(help="why the argmax is promoted")],
    ) -> None:
        """Promote a complete sweep's argmax: register its file with the decision."""
        s = settings()
        if not reason.strip():
            raise _fail("--reason must not be blank", USAGE_ERROR)
        if not file.is_file():
            raise _input_fail(f"no hypothesis file at {file}", settings)
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                outcome = promotion.promote(
                    conn, slug, file, reason, s, registered_by=_REGISTERED_BY
                )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        except (LabNotInitialised, *_LAB_REFUSALS) as exc:
            raise _lab_fail(exc, s) from None
        promoted = outcome.promoted
        _echo_scrubbed(
            f"decision {outcome.decision_id}: promotion of {outcome.variant.slug} "
            f"(sweep registration {outcome.sweep_id}) as hypothesis "
            f"{promoted.hypothesis_id}: {promoted.slug} ({promoted.family}), holdout "
            f"{promoted.holdout_start} to {promoted.holdout_end}",
            s,
        )

    @sweep_app.command("retire")
    def sweep_retire(
        slug: Annotated[str, typer.Argument(help="the sweep slug")],
        reason: Annotated[str, typer.Option(help="why the sweep is retired")],
    ) -> None:
        """Retire a sweep: it promotes nothing afterwards."""
        s = settings()
        if not reason.strip():
            raise _fail("--reason must not be blank", USAGE_ERROR)
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                decision_id = promotion.retire(conn, slug, reason)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        except (LabNotInitialised, *_LAB_REFUSALS) as exc:
            raise _lab_fail(exc, s) from None
        _echo_scrubbed(f"decision {decision_id}: sweep_retired for {slug}", s)

    lab_app = typer.Typer(no_args_is_help=True, help="The strategy lab's registry.")
    app.add_typer(lab_app, name="lab", rich_help_panel=_PANEL_BY_COMMAND["lab"])

    @lab_app.command("status")
    def lab_status_() -> None:
        """The store size, registry row counts, families, open sweeps and last runs."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            ledger = window.committed_ledger(window.read_ledger_texts(fetch=False))
            with open_read_only(s) as conn:
                schema.init_schema(conn)  # read-only: checks the version, never migrates
                status = sweep_report.lab_status(
                    conn,
                    s,
                    now=clock(),
                    exam_passed=None if ledger is None else exam_ledger.passed_families(ledger),
                    campaign_ks=None if ledger is None else exam_ledger.latest_campaign_ks(ledger),
                )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        except (LabNotInitialised, schema.RegistryNotInitialised, *_LAB_REFUSALS) as exc:
            raise _lab_fail(exc, s) from None
        _echo_scrubbed(sweep_report.format_lab_status(status), s)

    panel = _PANEL_BY_COMMAND["experiment"]
    experiment_app = typer.Typer(no_args_is_help=True, help="Pre-register and run experiments.")
    app.add_typer(experiment_app, name="experiment", rich_help_panel=panel)

    @experiment_app.command("register")
    def experiment_register(
        file: Annotated[Path, typer.Argument(help="the experiment file (docs/experiments/*.md)")],
    ) -> None:
        """Register an experiment file and print its registration and hashes."""
        s = settings()
        if not file.is_file():
            raise _input_fail(f"no experiment file at {file}", settings)
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            parsed = parse_experiment_file(file, _experiments_dir(s), settings=s)
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                record = research.register_experiment(conn, parsed, _REGISTERED_BY)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except _RESEARCH_REFUSALS as exc:
            raise _refusal(exc, s) from None
        basis = "confirmatory" if record.confirmatory else "exploratory"
        typer.echo(
            f"registration {record.registration_id}: {record.slug} ({record.kind}, stage "
            f"{record.stage}, {basis}, family {_fmt(record.family)})"
        )
        if record.amends_registration_id is not None:
            typer.echo(f"  amends registration {record.amends_registration_id}")
        typer.echo(
            f"  dataset {record.dataset_name}, window {record.window_start} to "
            f"{record.window_end}, splits {','.join(record.splits)}"
        )
        typer.echo(
            f"  budget {record.budget_runs} runs, {record.budget_configurations} configurations"
        )
        typer.echo(f"  params sha256 {record.params_sha256}")
        typer.echo(f"  doc sha256 {record.doc_sha256}")

    @experiment_app.command("open")
    def experiment_open(
        slug: Annotated[str, typer.Argument(help="the registered experiment slug")],
        dataset: Annotated[int, typer.Option(help="the dataset version id to bind")],
        split: Annotated[str, typer.Option(help="the split to bind")],
        config: Annotated[Path, typer.Option(help="the run's config, a JSON object file")],
        configurations: Annotated[
            int | None,
            typer.Option(
                help="configurations this run will evaluate (default: the file's "
                "study.configurations, else 1)"
            ),
        ] = None,
        spend_holdout: Annotated[
            bool, typer.Option(help="open a run touching a protected window (needs a reason)")
        ] = False,
        holdout_reason: Annotated[str | None, typer.Option(help="why the window is spent")] = None,
        holdout_repeat: Annotated[
            bool, typer.Option(help="spend an already-spent protected window again")
        ] = False,
        note: Annotated[str | None, typer.Option(help="a note stored with the run")] = None,
    ) -> None:
        """Open a run of a registered experiment and print its id."""
        if spend_holdout and _blank_text(holdout_reason):
            raise _fail("--spend-holdout needs a non-blank --holdout-reason", USAGE_ERROR)
        if holdout_reason is not None and not spend_holdout:
            raise _fail("--holdout-reason goes with --spend-holdout", USAGE_ERROR)
        if holdout_repeat and not spend_holdout:
            raise _fail("--holdout-repeat goes with --spend-holdout", USAGE_ERROR)
        if configurations is not None and configurations < 1:
            raise _fail("--configurations must be at least 1", USAGE_ERROR)
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        run_config = _read_config(config, s)
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                declared = _declared_configurations(
                    research.get_registration(conn, slug), configurations
                )
                handle = research.open_run(
                    conn,
                    slug,
                    dataset,
                    split,
                    run_config,
                    _REGISTERED_BY,
                    note,
                    flags=ResearchFlags(spend_holdout=spend_holdout, holdout_repeat=holdout_repeat),
                    reasons=ResearchReasons(holdout_reason=holdout_reason),
                    configurations=declared,
                    settings=s,
                )
                listed = research.list_runs(conn, registration=handle.slug)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except _RESEARCH_REFUSALS as exc:
            raise _refusal(exc, s) from None
        if handle.refusal is not None:
            typer.echo(f"run {handle.run_id}: {handle.refusal}")
            if handle.message:
                typer.echo(f"  {_scrubbed(handle.message, s)}")
            raise typer.Exit(USAGE_ERROR)
        run = next(r for r in listed if r.run_id == handle.run_id)
        typer.echo(
            f"run {handle.run_id}: open ({handle.slug}, dataset {handle.dataset.dataset_id}, "
            f"split {handle.split}, {handle.n_configurations_declared} configurations, "
            f"confirmatory basis {run.confirmatory_basis})"
        )
        if run.holdout_spent:
            typer.echo(f"  holdout spent{' (repeat)' if run.holdout_repeat else ''}")

    @experiment_app.command("abandon")
    def experiment_abandon(
        run: Annotated[int, typer.Option(help="the unfinished run to abandon")],
        reason: Annotated[str, typer.Option(help="why the run is abandoned")],
    ) -> None:
        """Close an unfinished run as `abandoned`."""
        if not reason.strip():
            raise _fail("--reason must not be blank", USAGE_ERROR)
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                handle = research.attach_run(conn, run, settings=s)
                research.close_run(conn, handle, "abandoned", reason)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except _RESEARCH_REFUSALS as exc:
            raise _refusal(exc, s) from None
        typer.echo(f"run {run}: abandoned ({handle.slug})")

    @experiment_app.command("study")
    def experiment_study(
        run: Annotated[int, typer.Option(help="the unfinished run to study")],
    ) -> None:
        """Run the event-study runner on an open run and record its result."""
        _experiment_study(settings(), run)

    @app.command(rich_help_panel=_PANEL_BY_COMMAND["experiments"])
    def experiments(
        registration: Annotated[str | None, typer.Option(help="only this slug")] = None,
        family: Annotated[str | None, typer.Option(help="only this family")] = None,
        kind: Annotated[str | None, typer.Option(help="only this kind")] = None,
        include_synthetic: Annotated[bool, typer.Option(help="list synthetic runs too")] = False,
    ) -> None:
        """List research runs newest first, with refused, failed and unfinished ones."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_read_only(s) as conn:
                schema.init_schema(conn)  # read-only: checks the version, never migrates
                listed = research.list_runs(conn, registration, family, kind, include_synthetic)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except (schema.ResearchNotInitialised, schema.RegistryNotInitialised):
            raise _fail("research registry not initialised", ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        typer.echo("id  experiment  kind  split  outcome  verdict  basis  flags  message")
        for r in listed:
            basis = "confirmatory" if r.confirmatory else "exploratory"
            message = _scrubbed(r.message, s).strip() if r.message else ""
            typer.echo(
                f"{r.run_id}  {r.slug}  {r.kind}  {r.split}  {r.outcome}  {_fmt(r.verdict)}  "
                f"{basis}  {_flag_names(r)}  {message}"
            )

    exposure_app = typer.Typer(
        no_args_is_help=True,
        help="Record desk-read exposure. There is no edit, delete or withdraw command.",
    )
    app.add_typer(exposure_app, name="exposure", rich_help_panel=_PANEL_BY_COMMAND["exposure"])

    @exposure_app.command("record")
    def exposure_record(
        candidate: Annotated[str, typer.Option(help="the candidate ref, e.g. #2689")],
        source: Annotated[str, typer.Option(help="store or open_data")],
        kill_line_url: Annotated[str, typer.Option(help="the frozen kill line's URL")],
        kill_line_file: Annotated[Path, typer.Option(help="a copy of the kill line")],
        kill_line_posted_at: Annotated[str, typer.Option(help="ISO time with an offset")],
        read_at: Annotated[str, typer.Option(help="ISO time with an offset")],
        window_start: Annotated[str, typer.Option(help="first day read, YYYY-MM-DD")],
        window_end: Annotated[str, typer.Option(help="last day read, YYYY-MM-DD")],
        configurations: Annotated[int, typer.Option(help="configurations the launch tried")],
        verdict: Annotated[str, typer.Option(help="pass, fail, insufficient or incomplete")],
        desk_read: Annotated[str, typer.Option(help="the note, under docs/research/")],
        family: Annotated[str | None, typer.Option(help="the hypothesis family")] = None,
        probe: Annotated[Path | None, typer.Option(help="the probe script")] = None,
        probe_sha256: Annotated[str | None, typer.Option(help="its declared SHA-256")] = None,
        probe_unavailable: Annotated[
            bool, typer.Option(help="the script no longer exists (open_data only)")
        ] = False,
        reason: Annotated[str | None, typer.Option(help="why the probe is unavailable")] = None,
        input_files: Annotated[
            list[Path] | None, typer.Option("--input", help="an input file (repeatable)")
        ] = None,
        pin: Annotated[
            list[str] | None, typer.Option(help="a data pin <name>=<value> (repeatable)")
        ] = None,
        audit_url: Annotated[str | None, typer.Option(help="the audit's URL")] = None,
        holdout_reason: Annotated[
            str | None, typer.Option(help="why a store record spends a holdout")
        ] = None,
        note: Annotated[str | None, typer.Option(help="a note stored with the record")] = None,
    ) -> None:
        """Record one desk-read launch and print its id. A repeat of a record prints
        the first id and writes nothing. Exit 2 on a refusal, with nothing written."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        if probe_unavailable != (reason is not None):
            raise _fail("--probe-unavailable and --reason go together", USAGE_ERROR)
        start = _parse_day("--window-start", window_start, settings)
        end = _parse_day("--window-end", window_end, settings)
        assert start is not None and end is not None
        spec = research.ExposureInput(
            candidate_ref=candidate,
            source=source,
            kill_line_url=kill_line_url,
            kill_line_file=kill_line_file,
            kill_line_posted_at=_parse_aware(
                "--kill-line-posted-at", kill_line_posted_at, settings
            ),
            read_at=_parse_aware("--read-at", read_at, settings),
            window_start=start,
            window_end=end,
            n_configurations=configurations,
            verdict=verdict,
            desk_read_path=desk_read,
            family=family,
            probe_path=probe,
            probe_sha256=probe_sha256,
            probe_unavailable_reason=reason if probe_unavailable else None,
            inputs=tuple(input_files or ()),
            pins=_exposure_pins(pin or (), settings),
            audit_url=audit_url,
            holdout_reason=holdout_reason,
            note=note,
        )
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                record = research.record_exposure(conn, spec, _REGISTERED_BY, settings=s)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except (*_RESEARCH_REFUSALS, OSError) as exc:
            raise _refusal(exc, s) from None
        _echo_scrubbed(f"exposure {record.exposure_id}", s)

    @app.command(rich_help_panel=_PANEL_BY_COMMAND["exposures"])
    def exposures(
        family: Annotated[str | None, typer.Option(help="only this family")] = None,
        candidate: Annotated[str | None, typer.Option(help="only this candidate")] = None,
        include_synthetic: Annotated[bool, typer.Option(help="list synthetic records too")] = False,
        candidates: Annotated[
            bool,
            typer.Option(
                help="list each candidate with its first read (needs --since; no --family "
                "or --candidate)"
            ),
        ] = False,
        since: Annotated[str | None, typer.Option(help="with --candidates, YYYY-MM-DD")] = None,
    ) -> None:
        """List desk-read exposure records newest first, or with `--candidates --since
        <date>` each distinct candidate read on or after the date (the search-tally check)."""
        s = settings()
        if candidates != (since is not None):
            raise _fail("--candidates and --since go together", USAGE_ERROR)
        if candidates and (family is not None or candidate is not None):
            raise _fail(
                "--candidates lists every candidate since the date: drop --family and "
                "--candidate (use them without --candidates)",
                USAGE_ERROR,
            )
        since_day = _parse_day("--since", since, settings)
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            with open_read_only(s) as conn:
                schema.init_schema(conn)  # read-only: checks the version, never migrates
                if since_day is not None:
                    found = research.exposure_candidates(conn, since_day, include_synthetic)
                    listed = []
                else:
                    found = []
                    listed = research.list_exposures(conn, family, candidate, include_synthetic)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except research.ExposuresNotInitialised as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        except (schema.ResearchNotInitialised, schema.RegistryNotInitialised):
            raise _fail("research registry not initialised", ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        if since_day is not None:
            _echo_scrubbed("candidate  first_read_at  records  verdicts  earlier_records", s)
            for c in found:
                _echo_scrubbed(
                    f"{c.candidate_ref}  {c.first_read_at.isoformat()}  {len(c.records)}  "
                    f"{','.join(c.verdicts)}  {'yes' if c.earlier_records else 'no'}",
                    s,
                )
            return
        _echo_scrubbed(
            "id  candidate  source  family  read_at  window  configs  verdict  holdout  "
            "probe  store",
            s,
        )
        for r in listed:
            _echo_scrubbed(_exposure_line(r), s)

    store_app = typer.Typer(no_args_is_help=True, help="Look after the store file.")
    app.add_typer(store_app, name="store", rich_help_panel=_PANEL_BY_COMMAND["store"])

    @store_app.command("backup")
    def store_backup() -> None:
        """Copy the store to `<store>.bak-YYYYMMDD-HHMM` (UTC), verify it byte for byte
        and write a manifest beside it. Refuses while the store is in use. Deletes nothing."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        commit, dirty = registry.code_version()
        try:
            result = store_backup_module.backup_store(
                s, now=clock(), git_commit=commit, code_dirty=dirty
            )
        except store_backup_module.BackupError as exc:
            raise _fail(_scrubbed(f"backup refused: {exc}", s), ExitCode.FAILED) from exc
        typer.echo(f"copy matches the store byte for byte: {result.copy_path}")
        if result.wal_copy_path is not None:
            typer.echo(f"log copy: {result.wal_copy_path}")
        typer.echo(f"manifest: {result.manifest_path}")
        typer.echo(f"code commit {result.git_commit}, schema version {result.schema_version}")

    @store_app.command("bank-filers")
    def store_bank_filers(
        assets: Annotated[
            Path | None,
            typer.Option(
                "--assets",
                help="an Alpaca GET /v2/assets file (the recorder's .json.gz, or a plain "
                "JSON list) to read for bank-level names no listing row carries",
            ),
        ] = None,
    ) -> None:
        """Read-only census of the banks that file with their regulator instead of
        EDGAR (#3078): per reviewed bank, the master rows, bars and delistings the
        store holds and any other company on its ticker. Writes nothing."""
        from tradepartner.store import bank_filers

        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        listed = None
        if assets is not None:
            try:
                listed = bank_filers.read_assets_file(assets)
            except (OSError, ValueError) as exc:
                raise _fail(_scrubbed(f"--assets {assets}: {exc}", s), ExitCode.FAILED) from None
        filers = bank_filers.load_bank_filers()
        try:
            with open_read_only(s) as conn:
                rows = bank_filers.census(conn, filers)
                held = bank_filers.held_tickers(conn) if listed is not None else frozenset()
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        for r in rows:
            f = r.filer
            exit_ = f"{f.exit_kind} closed {f.closed_on} last {f.last_exchange_session}"
            typer.echo(
                f"{f.ticker:<6} {r.status:<8} cik {f.edgar_cik or '-'} master "
                f"{','.join(r.master_ids) or '-'} bars {r.bars} last {r.last_bar or '-'} "
                f"delistings {r.delistings} | {f.regulator} {f.exchange} "
                f"{exit_ if f.exit_kind else 'listed'}"
            )
            for h in r.other_holders:
                typer.echo(
                    f"       ticker held by {h.security_id} ({h.name}) {h.exchange} "
                    f"from {h.valid_from}: another company"
                )
        if listed is not None:
            leads = bank_filers.candidates(listed, held)
            typer.echo(f"candidates (bank-level names, no listing row): {len(leads)}")
            for c in leads:
                typer.echo(f"  {c.symbol:<6} {c.exchange:<6} {c.status:<8} {c.name}")

    archive_app = typer.Typer(
        no_args_is_help=True, help="Move the old EDGAR cache into the archive."
    )
    app.add_typer(archive_app, name="archive", rich_help_panel=_PANEL_BY_COMMAND["archive"])

    @archive_app.command("migrate-cache")
    def archive_migrate_cache(
        apply_: Annotated[
            bool,
            typer.Option("--apply", help="do it; without this flag the plan is printed only"),
        ] = False,
    ) -> None:
        """Move the dead cache versions and the corpus raw files into the raw archive and
        copy `stamps/`. A dry run unless `--apply`; `--apply` refuses while the store is in
        use. No SEC request, no store row."""
        s = settings()
        try:
            lines, corrupt = archive_cmd.migrate_cache_checked(s, icloud(s), apply=apply_)
        except archive_cmd.REFUSALS as exc:
            raise _fail(
                _scrubbed(f"migrate-cache refused: {_describe(exc)}", s), ExitCode.FAILED
            ) from None
        for line in lines:
            _echo_scrubbed(line, s)
        if corrupt:
            raise typer.Exit(ExitCode.FAILED)

    @archive_app.command("restore")
    def archive_restore(
        path: Annotated[str, typer.Option("--path", help="a cache-relative file or folder")],
        run: Annotated[
            str | None, typer.Option("--run", help="restore a whole earlier run (default: latest)")
        ] = None,
    ) -> None:
        """Copy archived files back to their original paths and times. Never overwrites a
        local file; the archive keeps its copies."""
        s = settings()
        try:
            lines = archive_cmd.restore(s, icloud(s), path=path, run=run)
        except archive_cmd.REFUSALS as exc:
            raise _fail(
                _scrubbed(f"restore refused: {_describe(exc)}", s), ExitCode.FAILED
            ) from None
        for line in lines:
            _echo_scrubbed(line, s)

    @archive_app.command("rederive")
    def archive_rederive(
        mode: Annotated[str, typer.Option("--mode", help="the writer runs' mode, e.g. backfill")],
        accession: Annotated[
            list[str] | None, typer.Option("--accession", help="a Form 4 accession (repeatable)")
        ] = None,
        file_date: Annotated[
            list[str] | None,
            typer.Option("--file-date", help="a daily index file date, YYYY-MM-DD (repeatable)"),
        ] = None,
        release: Annotated[
            str | None,
            typer.Option("--release", help="write inside this open data release (else a dry run)"),
        ] = None,
        expect: Annotated[
            int | None, typer.Option("--expect", help="the dry run's correction count")
        ] = None,
        expect_digest: Annotated[
            str | None, typer.Option("--expect-digest", help="the dry run's correction digest")
        ] = None,
    ) -> None:
        """Re-parse the archived raw bodies behind the named rows and correct what a parser
        mistake left wrong, keeping each row's known_at. A dry run unless `--release` (with
        `--expect` and `--expect-digest`). Reads only the raw archive, never SEC."""
        s = settings()
        try:
            days = [date.fromisoformat(d) for d in file_date or ()]
        except ValueError as exc:
            raise _fail(
                _scrubbed(f"rederive refused: --file-date {exc}", s), ExitCode.USAGE
            ) from None
        try:
            lines = archive_cmd.rederive(
                s,
                icloud(s),
                mode=mode,
                accessions=accession or [],
                file_dates=days,
                release=release,
                expect=expect,
                expect_digest=expect_digest,
            )
        except archive_cmd.REFUSALS as exc:
            raise _fail(
                _scrubbed(f"rederive refused: {_describe(exc)}", s), ExitCode.FAILED
            ) from None
        for line in lines:
            _echo_scrubbed(line, s)

    dataset_app = typer.Typer(no_args_is_help=True, help="Register research datasets.")
    app.add_typer(dataset_app, name="dataset", rich_help_panel=_PANEL_BY_COMMAND["dataset"])

    @dataset_app.command(
        "register",
        context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    )
    def dataset_register(
        ctx: typer.Context,
        name: Annotated[str, typer.Option(help="the dataset name")],
        version: Annotated[str, typer.Option(help="the version label")],
        path: Annotated[Path, typer.Option(help="the export: a tabular file or a directory")],
        event_start: Annotated[str, typer.Option(help="earliest source event, YYYY-MM-DD")],
        event_end: Annotated[str, typer.Option(help="latest source event, YYYY-MM-DD")],
        event_column: Annotated[
            str | None, typer.Option(help="the export's event-date column")
        ] = None,
        split_json: Annotated[
            Path | None, typer.Option(help='the split file, {"splits": [...]} per row')
        ] = None,
        sealed: Annotated[
            list[str] | None, typer.Option(help="a sealed split name (repeatable)")
        ] = None,
        locked: Annotated[bool, typer.Option(help="the export is a locked label set")] = False,
        seed: Annotated[
            int | None, typer.Option(help="the seed the splits were drawn with")
        ] = None,
        note: Annotated[str | None, typer.Option(help="a note stored with the version")] = None,
    ) -> None:
        """Register a dataset version. `--sealed-period <start> <end>` (repeatable)
        seals a period of source events."""
        periods = _sealed_periods(ctx.args, settings)
        start = _parse_day("--event-start", event_start, settings)
        end = _parse_day("--event-end", event_end, settings)
        assert start is not None and end is not None
        s = settings()
        explicit_sealed = tuple(sealed or ())
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            if not path.exists():
                raise ExperimentFileError(f"no export at {path}")
            if split_json is not None and event_column is None:
                raise ExperimentFileError(
                    "split without event column: --split-json needs --event-column"
                )
            unknown = sorted(set(explicit_sealed) - set(SPLITS))
            if unknown:
                raise ExperimentFileError(f"--sealed {unknown}: not among the splits {SPLITS}")
            if path.is_dir() and explicit_sealed:
                raise ExperimentFileError(
                    "sealed split without period: a directory export has no event column, "
                    "so it cannot seal a split"
                )
            if path.is_dir() and event_column is not None:
                raise ExperimentFileError(
                    "--event-column needs a tabular export; a directory export has no rows"
                )
            sha = hash_export(path)
            values = read_event_column(path, event_column) if event_column is not None else None
            n_rows: int | None = None
            if values is not None:
                n_rows = len(values)
                check_declared_event_span(start, end, *event_span(values), path=path)
            elif path.is_file() and path.suffix in _TABULAR_SUFFIXES:
                n_rows = _read_tabular(path).height
            assignment = load_split_assignment(split_json) if split_json is not None else None
            spans = (
                split_event_spans(values, assignment)
                if values is not None and assignment is not None
                else None
            )
            all_sealed = effective_sealed_splits(explicit_sealed, assignment or ())
            sealed_row_dates: dict[str, list[date]] = {}
            for split in sorted(all_sealed):
                if values is None:
                    raise ExperimentFileError(
                        f"sealed split without period: {split!r} is sealed, which needs "
                        "--event-column and a sealed period holding its rows"
                    )
                # `full` and `none` bind every row (req 3), so sealing one
                # seals every row, whatever the split file labels them.
                rows = (
                    list(values)
                    if split in EVERY_ROW_SPLITS or assignment is None
                    else [v for v, a in zip(values, assignment, strict=True) if a == split]
                )
                check_sealed_split_has_period(split, rows, periods)
                sealed_row_dates[split] = rows
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                record = research.register_dataset(
                    conn,
                    name=name,
                    version=version,
                    path=str(path.resolve()),
                    sha256=sha,
                    event_start=start,
                    event_end=end,
                    n_rows=n_rows,
                    event_column=event_column,
                    split_path=str(split_json.resolve()) if split_json is not None else None,
                    split_sha256=hash_file(split_json) if split_json is not None else None,
                    split_spans=spans,
                    sealed_splits=sorted(all_sealed),
                    sealed_periods=periods,
                    split_row_dates=sealed_row_dates or None,
                    locked=locked,
                    seed=seed,
                    note=note,
                )
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except _DATASET_REFUSALS as exc:
            raise _refusal(exc, s) from None
        typer.echo(
            f"dataset {record.dataset_id}: {record.name} {record.version}, "
            f"{_fmt(record.n_rows)} rows, events {record.event_start} to {record.event_end}"
        )
        typer.echo(f"  sha256 {record.sha256}")
        if record.split_sha256 is not None:
            typer.echo(f"  split file sha256 {record.split_sha256}")
        for split_name, (first, last) in sorted(record.split_spans.items()):
            typer.echo(f"  split {split_name}: {first} to {last}")
        typer.echo(
            f"  sealed splits {','.join(record.sealed_splits) or '-'}, sealed periods "
            + (", ".join(f"{a} to {b}" for a, b in record.sealed_periods) or "-")
        )
        typer.echo(f"  locked {_fmt(record.locked)}, seed {_fmt(record.seed)}")

    # --- Research labeling (research-labeling spec C12, #1330; plan T124) -------------

    corpus_app = typer.Typer(no_args_is_help=True, help="Fetch research corpora from EDGAR.")
    app.add_typer(corpus_app, name="corpus", rich_help_panel=_PANEL_BY_COMMAND["corpus"])
    corpus_fetch_app = typer.Typer(no_args_is_help=True, help="Fetch one corpus.")
    corpus_app.add_typer(corpus_fetch_app, name="fetch")

    @corpus_fetch_app.command("departure-reason")
    def corpus_fetch_departure_reason(
        since: Annotated[
            str, typer.Option(help="first Form 25 filing date, YYYY-MM-DD")
        ] = departure_fetch.POPULATION_START.isoformat(),
        until: Annotated[
            str | None, typer.Option(help="last Form 25 filing date (default: today, UTC)")
        ] = None,
        cik: Annotated[
            list[str] | None, typer.Option("--cik", help="only this issuer CIK (repeatable)")
        ] = None,
        limit: Annotated[
            int | None, typer.Option(help="only the first n accessions by filing date")
        ] = None,
        max_requests: Annotated[
            int,
            typer.Option(
                help="stop before the SGML headers and 8-Ks when more requests than this remain"
            ),
        ] = departure_fetch.DEFAULT_MAX_REQUESTS,
    ) -> None:
        """Fetch the departure-reason corpus (Form 25s, notices, one 8-K each)."""
        start = _parse_day("--since", since, settings)
        assert start is not None
        end = _parse_day("--until", until, settings)
        if limit is not None and limit < 1:
            raise _fail("--limit must be at least 1", USAGE_ERROR)
        if max_requests < 0:
            raise _fail("--max-requests must be at least 0", USAGE_ERROR)
        ciks = tuple(c.strip() for c in cik or ())
        bad = [c for c in ciks if not (c.isascii() and c.isdigit())]
        if bad:
            raise _input_fail(f"--cik must be digits: {', '.join(bad)}", settings)
        s = settings()
        missing = _missing_secrets(s, "edgar")
        if missing:
            raise _fail(f"missing required secret(s): {', '.join(missing)}", USAGE_ERROR)
        now = ensure_tz_aware_utc(clock(), field_name="clock()")
        last = end if end is not None else now.date()
        if last < start:
            what = f"--until {last}" if end is not None else f"today ({last}, the default --until)"
            raise _fail(f"--since {start} is after {what}", USAGE_ERROR)
        try:
            result = departure_fetch.fetch_departure_corpus(
                since=start,
                until=last,
                ciks=ciks,
                limit=limit,
                settings=s,
                client=edgar_client,
                now=now,
                max_requests=max_requests,
                report=lambda line: _echo_scrubbed(line, s),
            )
        except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
            raise _fail(
                _scrubbed(f"corpus fetch failed: {_describe(exc)}", s), ExitCode.FAILED
            ) from None
        counts = result.counts.as_json()
        _echo_scrubbed(f"corpus {result.corpus_path}", s)
        _echo_scrubbed(f"  counts {result.counts_path}", s)
        typer.echo("  " + ", ".join(f"{k} {v}" for k, v in counts.items()))

    explore_app = typer.Typer(
        no_args_is_help=True, help="Exploratory event questions (reads only, registers nothing)."
    )
    app.add_typer(explore_app, name="explore", rich_help_panel=_PANEL_BY_COMMAND["explore"])

    @explore_app.command("run")
    def explore_run(
        file: Annotated[Path, typer.Argument(help="a TOML question file")],
        cost_bp: Annotated[
            float | None, typer.Option("--cost-bp", help="round-trip cost in bp, off by default")
        ] = None,
    ) -> None:
        """Answer a question file from the as-of readers; never writes to the store."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            report = explore_runner.run_file(file, s, clock(), cost_bp)
        except (explore_spec.QuestionError, discovery_records.RecordError, OSError) as exc:
            raise _fail(_scrubbed(f"explore: {exc}", s), ExitCode.FAILED) from None
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        _echo_scrubbed(report, s)

    @explore_app.command("frame")
    def explore_frame(
        file: Annotated[
            Path, typer.Argument(help="a TOML question file (event, universe, horizons)")
        ],
    ) -> None:
        """Write the question's event frame (one parquet row per event) under discovery/frames/."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            report = explore_runner.frame_file(file, s, clock())
        except (explore_spec.QuestionError, OSError) as exc:
            raise _fail(_scrubbed(f"explore: {exc}", s), ExitCode.FAILED) from None
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except schema.SchemaVersionError as exc:
            raise _fail(_scrubbed(str(exc), s), ExitCode.FAILED) from None
        _echo_scrubbed(report, s)

    @explore_app.command("log")
    def explore_log() -> None:
        """Print the exploration log with its count."""
        _echo_scrubbed(explore_runner.format_log(settings()), settings())

    discovery_app = typer.Typer(
        no_args_is_help=True,
        help="The discovery engine: records (findings; reads no store) and scheduled jobs (#3784).",
    )
    app.add_typer(discovery_app, name="discovery", rich_help_panel=_PANEL_BY_COMMAND["discovery"])

    @discovery_app.command("nightly")
    def discovery_nightly_cmd() -> None:
        """Resolve ledgers, read guards, back up the JSONL records; one failing step alerts and
        the rest still run. Exit 1 if any step failed or needs attention (an engaged switch)."""
        s = settings()
        results = discovery_nightly.nightly(s, clock, typer.echo)
        raise typer.Exit(ExitCode.OK if all(r.ok for r in results) else ExitCode.FAILED)

    @discovery_app.command("status")
    def discovery_status_cmd() -> None:
        """One-line health: last nightly, each book's switch and reconcile, records backup."""
        healthy, line = discovery_nightly.status_line(settings(), clock)
        typer.echo(line)
        raise typer.Exit(ExitCode.OK if healthy else ExitCode.FAILED)

    @discovery_app.command("trading-day")
    def discovery_trading_day_cmd() -> None:
        """Exit 0 on a trading day (US Eastern), 3 on a non-trading day; used by the desk plists."""
        raise typer.Exit(
            ExitCode.OK if discovery_nightly.is_trading_day(clock) else ExitCode.NON_TRADING_DAY
        )

    @discovery_app.command("ping")
    def discovery_ping_cmd(
        job: Annotated[str, typer.Argument(help="discovery, desk or note")],
        fail: Annotated[bool, typer.Option("--fail", help="ping the /fail URL")] = False,
    ) -> None:
        """Ping a job's off-Mac heartbeat (what the desk and note launchd jobs call)."""
        if job not in discovery_nightly.JOBS:
            raise _fail(f"unknown heartbeat job {job!r}", ExitCode.USAGE)
        discovery_nightly.ping(settings(), job, ok=not fail)

    @discovery_app.command("alert")
    def discovery_alert_cmd(
        job: Annotated[str, typer.Argument(help="the failed job: desk, note or discovery")],
        message: Annotated[str, typer.Option(help="what failed (exit code, run id)")],
        book: Annotated[str, typer.Option(help="the book the run was for, if any")] = "",
    ) -> None:
        """Raise one `run_failed` alert for a scheduled job's failed run (#3940): journaled
        and delivered, or delivered without the store when it is busy. Exit 1 when it could
        not be delivered at all."""
        if job not in discovery_nightly.JOBS:
            raise _fail(f"unknown job {job!r}", ExitCode.USAGE)
        s = settings()
        line = discovery_nightly.alert_job(s, clock, job, book, message)
        _echo_scrubbed(f"alert: {line}", s)
        if line.startswith("not delivered"):
            raise typer.Exit(ExitCode.FAILED)

    @discovery_app.command("findings")
    def discovery_findings() -> None:
        """List every finding with its derived status; refuses if the chain is broken."""
        s = settings()
        try:
            rows = discovery_records.verified_rows(discovery_records.findings_path(s.store.path))
        except (discovery_records.RecordError, OSError) as exc:
            raise _fail(_scrubbed(f"discovery: {exc}", s), ExitCode.FAILED) from None
        _echo_scrubbed(discovery_records.format_findings(rows), s)

    @discovery_app.command("map")
    def discovery_map_cmd(
        gaps: Annotated[
            bool, typer.Option("--gaps", help="open questions and untested explanations")
        ] = False,
    ) -> None:
        """Render current findings by domain and subject."""
        s = settings()
        try:
            rows = discovery_records.verified_rows(discovery_records.findings_path(s.store.path))
            output = discovery_map.render(rows, gaps=gaps)
        except (discovery_records.RecordError, OSError) as exc:
            raise _fail(_scrubbed(f"discovery: {exc}", s), ExitCode.FAILED) from None
        _echo_scrubbed(output, s)

    @discovery_app.command("map-backfill")
    def discovery_map_backfill() -> None:
        """Append checked-in metadata for historical f-1 through f-30 where present."""
        s = settings()
        try:
            seed = discovery_map.seed()
            count = discovery_map.backfill(
                discovery_records.findings_path(s.store.path),
                seed["findings"],
                clock(),
                seed["pins"],
            )
            linked = discovery_map.backfill_rechecks(
                discovery_records.findings_path(s.store.path),
                seed["replacements"],
                clock(),
                seed["pins"],
            )
        except (discovery_records.RecordError, OSError) as exc:
            raise _fail(_scrubbed(f"discovery: {exc}", s), ExitCode.FAILED) from None
        typer.echo(f"appended {count} metadata row(s) and {linked} supersession row(s)")

    @discovery_app.command("data-flaw")
    def discovery_data_flaw(
        input_name: Annotated[str, typer.Argument(help="source.table.column")],
        reason: Annotated[str, typer.Option("--reason")],
    ) -> None:
        """Append an input flaw; dependent findings become suspect."""
        s = settings()
        try:
            discovery_records.append_data_flaw(
                discovery_records.findings_path(s.store.path), input_name, reason, clock()
            )
        except (discovery_records.RecordError, OSError) as exc:
            raise _fail(_scrubbed(f"discovery: {exc}", s), ExitCode.FAILED) from None
        _echo_scrubbed(f"recorded data flaw for {input_name}", s)

    @discovery_app.command("finding-status")
    def discovery_finding_status(
        finding_id: Annotated[str, typer.Argument()],
        event: Annotated[str, typer.Option("--event")],
        reason: Annotated[str, typer.Option("--reason")],
        replacement: Annotated[str | None, typer.Option("--replacement")] = None,
    ) -> None:
        """Append suspect, superseded_by or rechecked_by for a finding."""
        if event not in ("suspect", "superseded_by", "rechecked_by"):
            raise _fail("discovery: invalid finding-status event", ExitCode.USAGE)
        s = settings()
        try:
            discovery_records.append_status(
                discovery_records.findings_path(s.store.path),
                finding_id,
                event,
                reason,
                clock(),
                replacement=replacement,
            )
        except (discovery_records.RecordError, OSError) as exc:
            raise _fail(_scrubbed(f"discovery: {exc}", s), ExitCode.FAILED) from None
        typer.echo(f"recorded {event} for {finding_id}")

    @discovery_app.command("record-campaign")
    def discovery_record_campaign(
        folder: Annotated[Path, typer.Argument(help="the campaign folder (has LOOKLOG.txt)")],
        question_id: Annotated[str, typer.Option("--question-id")],
        statement: Annotated[str, typer.Option("--statement", help="one aggregate sentence")],
        kind: Annotated[str, typer.Option("--kind", help="effect, information_value or null")],
        target: Annotated[str, typer.Option("--target", help="return, risk or business")],
        window_start: Annotated[str, typer.Option("--window-start")],
        window_end: Annotated[str, typer.Option("--window-end")],
        n_events: Annotated[int, typer.Option("--n-events")],
        n_independent: Annotated[int, typer.Option("--n-independent")],
        looks_in_question: Annotated[int, typer.Option("--looks-in-question")],
        looks_total: Annotated[int, typer.Option("--looks-total")],
        effect: Annotated[float | None, typer.Option("--effect")] = None,
        t: Annotated[float | None, typer.Option("--t")] = None,
        era_sign: Annotated[
            list[int] | None, typer.Option("--era-sign", help="+1, -1 or 0, once per era")
        ] = None,
        data_gap: Annotated[list[str] | None, typer.Option("--data-gap")] = None,
        topic: Annotated[list[str] | None, typer.Option("--topic")] = None,
        inform: Annotated[list[str] | None, typer.Option("--inform")] = None,
        method: Annotated[str | None, typer.Option("--method")] = None,
        input_name: Annotated[list[str] | None, typer.Option("--input")] = None,
        population: Annotated[str | None, typer.Option("--population")] = None,
        market_state: Annotated[str | None, typer.Option("--market-state")] = None,
        market_state_known_at: Annotated[
            str | None, typer.Option("--market-state-known-at")
        ] = None,
        question_resolution: Annotated[str | None, typer.Option("--question-resolution")] = None,
        data_use: Annotated[str, typer.Option("--data-use")] = "research_only:unspecified",
    ) -> None:
        """Enter an outside campaign's aggregates, its folder path and its LOOKLOG hash."""
        s = settings()
        try:
            row = discovery_records.record_campaign(
                discovery_records.findings_path(s.store.path),
                known_at=clock(),
                folder=folder,
                question_id=question_id,
                statement=statement,
                kind=kind,
                target=target,
                window=(window_start, window_end),
                effect=effect,
                t=t,
                n_events=n_events,
                n_independent=n_independent,
                era_signs=era_sign or [],
                looks_in_question=looks_in_question,
                looks_total=looks_total,
                data_gaps=data_gap,
                topics=topic,
                informs=inform,
                method=method,
                inputs=input_name,
                population=population,
                question_resolution=question_resolution,
                market_state=market_state,
                market_state_known_at=(
                    datetime.fromisoformat(market_state_known_at)
                    if market_state_known_at is not None
                    else None
                ),
                data_use=data_use,
            )
        except (discovery_records.RecordError, OSError, ValueError) as exc:
            raise _fail(_scrubbed(f"discovery: {exc}", s), ExitCode.FAILED) from None
        typer.echo(f"recorded {row['id']} ({kind}, {target}) from {folder}")

    research_app = typer.Typer(
        no_args_is_help=True, help="Research labeling under ADR 0013 (run by the owner)."
    )
    app.add_typer(research_app, name="research", rich_help_panel=_PANEL_BY_COMMAND["research"])

    analyst_app = typer.Typer(
        no_args_is_help=True,
        help="Read-only primary-source lookups for an analyst agent (data keys only).",
    )
    app.add_typer(analyst_app, name="analyst", rich_help_panel=_PANEL_BY_COMMAND["analyst"])

    def _research_tool(
        command: str,
        args: dict[str, Any],
        run_id: str | None,
        as_json: bool,
        call: Callable[[Settings], research_tools.ToolResult],
    ) -> None:
        """One read-only research command: load settings here (the caller never sees a
        key), run it, print the marked output, append one line to the research log."""
        s = settings()
        status, out = 0, ""
        try:
            research_tools.validate_run_id(run_id)
            result = call(s)
            status, out = result.status, research_tools.render(result, as_json=as_json)
        except research_tools.ResearchToolError as exc:
            status, out = exc.status, f"research {command} failed: {exc}"
        except (alpaca_raw.AlpacaCredentialsError, fred_raw.FredCredentialsError) as exc:
            out = f"research {command} failed: {exc}"
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            out = f"research {command} failed: EDGAR or data host answered HTTP {status}"
        except (httpx.HTTPError, OSError, ValueError, RuntimeError, KeyError) as exc:
            out = f"research {command} failed: {type(exc).__name__}"
        out = _scrubbed(out, s)
        research_tools.append_log_quietly(
            research_tools.log_path(s),
            command=command,
            args={k: _scrubbed(str(v), s) if isinstance(v, str) else v for k, v in args.items()},
            run_id=None if run_id is None else _scrubbed(run_id, s),
            status=status,
            text=out,
        )
        if out.startswith(f"research {command} failed"):
            raise _fail(out, ExitCode.FAILED)
        typer.echo(out)

    @analyst_app.command("filings")
    def research_filings(
        ticker: Annotated[str, typer.Option(help="ticker symbol")],
        form: Annotated[str, typer.Option(help="comma list of form types")] = "10-K,10-Q,8-K",
        limit: Annotated[int, typer.Option(help="most filings to list")] = 10,
        run_id: _ResearchRunOpt = None,
        json_out: _ResearchJsonOpt = False,
    ) -> None:
        """List a company's recent EDGAR filings (read-only; third-party text)."""
        _research_tool(
            "filings",
            {"ticker": ticker, "form": form, "limit": limit},
            run_id,
            json_out,
            lambda s: research_tools.filings(s, ticker, form, limit),
        )

    @analyst_app.command("filing")
    def research_filing(
        accession: Annotated[str, typer.Option(help="accession number, 0000320193-24-000123")],
        ticker: Annotated[
            str | None, typer.Option(help="the issuer, when an agent filed it")
        ] = None,
        section: Annotated[
            str, typer.Option(help="mdna, risk, 8k (an 8-K's items) or all")
        ] = "all",
        exhibit: Annotated[
            str | None, typer.Option(help="99.x exhibit number, or list for filing documents")
        ] = None,
        max_chars: Annotated[int, typer.Option(help="most characters to print")] = 20_000,
        run_id: _ResearchRunOpt = None,
        json_out: _ResearchJsonOpt = False,
    ) -> None:
        """Print a filing's main document or indexed exhibit as plain text."""
        _research_tool(
            "filing",
            {
                "accession": accession,
                "ticker": ticker,
                "section": section,
                "exhibit": exhibit,
                "max_chars": max_chars,
            },
            run_id,
            json_out,
            lambda s: research_tools.filing(s, accession, ticker, section, max_chars, exhibit),
        )

    @analyst_app.command("search")
    def research_search(
        query: Annotated[str, typer.Option(help="words to find in filings")],
        ticker: Annotated[str | None, typer.Option(help="limit to one company")] = None,
        since: Annotated[str | None, typer.Option(help="earliest filing date, YYYY-MM-DD")] = None,
        limit: Annotated[int, typer.Option(help="most hits to list")] = 10,
        run_id: _ResearchRunOpt = None,
        json_out: _ResearchJsonOpt = False,
    ) -> None:
        """EDGAR full-text search over filings (read-only; third-party text)."""
        _research_tool(
            "search",
            {"query": query, "ticker": ticker, "since": since, "limit": limit},
            run_id,
            json_out,
            lambda s: research_tools.search(s, query, ticker, since, limit),
        )

    @analyst_app.command("news")
    def research_news(
        ticker: Annotated[str, typer.Option(help="ticker symbol")],
        since: Annotated[str | None, typer.Option(help="earliest date, YYYY-MM-DD")] = None,
        limit: Annotated[int, typer.Option(help="most items to list")] = 10,
        run_id: _ResearchRunOpt = None,
        json_out: _ResearchJsonOpt = False,
    ) -> None:
        """Recent Alpaca news for a ticker (read-only; third-party text)."""
        _research_tool(
            "news",
            {"ticker": ticker, "since": since, "limit": limit},
            run_id,
            json_out,
            lambda s: research_tools.news(s, ticker, since, limit),
        )

    @analyst_app.command("quote")
    def research_quote(
        ticker: Annotated[str, typer.Option(help="ticker symbol")],
        run_id: _ResearchRunOpt = None,
        json_out: _ResearchJsonOpt = False,
    ) -> None:
        """Latest daily bar and trade from Alpaca data (read-only)."""
        _research_tool(
            "quote", {"ticker": ticker}, run_id, json_out, lambda s: research_tools.quote(s, ticker)
        )

    @analyst_app.command("series")
    def research_series(
        series_id: Annotated[str, typer.Option("--id", help="FRED series id, e.g. DTB3")],
        since: Annotated[str | None, typer.Option(help="earliest date, YYYY-MM-DD")] = None,
        run_id: _ResearchRunOpt = None,
        json_out: _ResearchJsonOpt = False,
    ) -> None:
        """A FRED series (read-only)."""
        _research_tool(
            "series",
            {"id": series_id, "since": since},
            run_id,
            json_out,
            lambda s: research_tools.series(s, series_id, since),
        )

    frame_app = typer.Typer(no_args_is_help=True, help="Build research frames.")
    research_app.add_typer(frame_app, name="frame")
    frame_build_app = typer.Typer(no_args_is_help=True, help="Build one frame.")
    frame_app.add_typer(frame_build_app, name="build")

    @frame_build_app.command("departure-reason")
    def frame_build_departure_reason(
        corpus: Annotated[Path, typer.Option(help="the corpus file (corpus.jsonl)")],
        as_of: Annotated[str, typer.Option(help="t, an ISO datetime with its UTC offset")],
        register_: Annotated[
            bool, typer.Option("--register", help="register the frame as a dataset version")
        ] = False,
    ) -> None:
        """Build the departure-reason frame: the rule answer of every listing end at t."""
        t = _parse_as_of(as_of, settings)
        s = settings()
        if t > ensure_tz_aware_utc(clock(), field_name="clock()"):
            raise _fail(f"--as-of {t.isoformat()} is in the future", USAGE_ERROR)
        if not corpus.is_file():
            raise _input_fail(f"no corpus file at {corpus}", settings)
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            result = labeling_frame.build_frame(corpus, t, s)
            record = None
            if register_:
                with open_for_write(s) as conn:
                    schema.init_schema(conn)
                    record = labeling_frame.register(conn, result)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except (*_LABELING_REFUSALS, KeyError) as exc:
            raise _refusal(exc, s) from None
        _echo_scrubbed(f"frame {result.frame_path}", s)
        typer.echo(
            f"  sha256 {result.sha256}, {result.n_rows} rows, events {result.event_start} "
            f"to {result.event_end}, as of {t.isoformat()}"
        )
        typer.echo("  " + ", ".join(f"{k} {v}" for k, v in result.counts.as_json().items()))
        for label, rows in (
            ("delistings ending no listing", result.delistings_ending_no_listing),
            ("unmatched delistings", result.unmatched_delistings),
        ):
            ids = sorted({r.security_id for r in rows})
            typer.echo(f"  {label}: {len(rows)}" + (f" ({', '.join(ids)})" if ids else ""))
        if record is not None:
            typer.echo(f"dataset {record.dataset_id}: {record.name} {record.version}")
            return
        _echo_scrubbed(
            f"register it with: tradepartner dataset register --name {FRAME_DATASET} "
            f"--version {result.sha256[:12]} --path {result.frame_path} --event-start "
            f"{result.event_start} --event-end {result.event_end} "
            "--event-column form25_accepted_at",
            s,
        )

    @research_app.command("gold")
    def research_gold(
        frame: Annotated[
            int | None, typer.Option(help="the departure-reason-frame dataset id (new session)")
        ] = None,
        seed: Annotated[int | None, typer.Option(help="the registered seed (new session)")] = None,
        n: Annotated[
            int | None,
            typer.Option("--n", help=f"cases to draw (new session; default {GOLD_N_DEFAULT})"),
        ] = None,
        exclude: Annotated[
            Path | None, typer.Option(help="the exclusion CSV (new session)")
        ] = None,
        seeds: Annotated[
            Path | None,
            typer.Option(help="the seeded error set CSV with pre-fix rule answers (new session)"),
        ] = None,
        lock: Annotated[
            bool, typer.Option("--lock", help="lock a complete session; opens no page")
        ] = False,
        extend: Annotated[
            int | None,
            typer.Option(
                "--extend",
                help="the new overall n of a complete session under the floor (#1492)",
            ),
        ] = None,
    ) -> None:
        """Label the gold sample on the local review page: build the session, or resume
        it with no flags; the session is locked once every case is answered."""
        s = settings()
        given = any(v is not None for v in (frame, seed, n, exclude, seeds))
        if lock and given:
            raise _fail("--lock runs alone, on the existing session", USAGE_ERROR)
        if extend is not None and (given or lock):
            raise _fail("--extend runs alone, on the existing session", USAGE_ERROR)
        path = gold.session_path(s)
        try:
            if not path.with_name("lock.json").exists():
                _gold_floor(s)  # a missing or broken pilot file refuses before any labelling
            if path.exists():
                session = gold.open_gold_session(
                    path, gold.GoldFlags(frame, seed, n, exclude, seeds), settings=s
                )
                if extend is not None:
                    before = session.n
                    extended = gold.extend_gold_session(session, extend)
                    session = extended.session
                    typer.echo(
                        f"gold session extended: n {before} -> {session.n}, "
                        f"{len(extended.added)} pilot case(s) added in round "
                        f"{extended.draw_round}, {len(extended.flipped)} seed(s) now in the "
                        "random draw"
                    )
            elif lock or extend is not None:
                raise _input_fail(f"no gold session at {path} to lock or extend", settings)
            else:
                if frame is None or seed is None or exclude is None or seeds is None:
                    raise _fail(
                        "a new gold session needs --frame, --seed, --exclude and --seeds",
                        USAGE_ERROR,
                    )
                seed_file = gold.read_seed_file(seeds)
                seed_cases = seed_file.seeds
                if (missing := _store_missing(s)) is not None:
                    raise missing
                with open_read_only(s) as conn:
                    row = research.get_dataset(conn, frame)
                if row.name != FRAME_DATASET:
                    raise ExperimentFileError(
                        f"dataset {frame} is {row.name!r}, not a {FRAME_DATASET}"
                    )
                built = gold.build_gold_session(
                    gold.FrameExport(frame, _export_path(s, row), row.sha256),
                    seed,
                    GOLD_N_DEFAULT if n is None else n,
                    exclude,
                    settings=s,
                    seed_cases=seed_cases,
                    seeds_sha256=seed_file.sha256,
                )
                session = built.session
                x = built.exclusion
                typer.echo(
                    f"exclusion: {x.accessions_matched} accessions matched, {x.ciks} issuer "
                    f"CIKs, {x.rows_removed} rows removed, sha256 {x.sha256}"
                )
                if x.unmatched:
                    typer.echo(f"  accessions matching no frame row: {', '.join(x.unmatched)}")
                gated = [c for c in session.seed_cases.values() if c.row in scoring.GATED_SEED_ROWS]
                typer.echo(
                    f"seeds: {len(session.seed_cases)} of {len(seed_cases)} in the frame, "
                    f"{len(gated)} gated (row 6 or 7)"
                )
                if not gated:
                    typer.echo("  no gated seed: seeded_recall will be null (no claim)")
                if built.seed_cases_missing:
                    typer.echo(
                        f"  seeds the frame does not hold (dropped): "
                        f"{', '.join(built.seed_cases_missing)}"
                    )
            if lock:
                _settle_gold(session, s, recovery=True)
                return
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except _LABELING_REFUSALS as exc:
            raise _refusal(exc, s) from None
        splits = [c.split for c in session.cases]
        typer.echo(
            f"gold session: {len(session.cases)} cases ({splits.count('dev')} dev, "
            f"{splits.count('pilot')} pilot), {_gold_open_count(session)} open"
        )
        _launch(launcher, _page_argv(session.session_file))
        try:  # the session's state is its working file, read again by every step
            _settle_gold(session, s, recovery=False)
        except _LABELING_REFUSALS as exc:
            raise _refusal(exc, s) from None

    @research_app.command("review")
    def research_review(
        run: Annotated[int, typer.Option("--run", help="the unfinished batch run to review")],
        finish: Annotated[
            bool, typer.Option("--finish", help="finish a fully decided session; opens no page")
        ] = False,
    ) -> None:
        """Review a batch's shortlist on the local review page; the run is finished once
        every item is decided."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        version = _code_version_text()
        try:
            session = review.build_review_session(
                run, settings=s, connect=lambda: open_read_only(s), code_version=version
            )
            if finish:
                _settle_review(session, s, recovery=True)
                return
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except _LABELING_REFUSALS as exc:
            raise _refusal(exc, s) from None
        open_count = _review_open_count(session)
        typer.echo(f"review session: run {run}, {len(session.items)} items, {open_count} open")
        _launch(launcher, _page_argv(session.review_path, "--code-version", version))
        try:
            _settle_review(session, s, recovery=False)
        except _LABELING_REFUSALS as exc:
            raise _refusal(exc, s) from None

    @research_app.command("label")
    def research_label(
        slug: Annotated[str, typer.Argument(help="the registered experiment slug")],
        dataset: Annotated[int, typer.Option(help="the dataset version id to bind")],
        split: Annotated[str, typer.Option(help="the split to bind")],
        model: Annotated[
            str | None, typer.Option(help="the pinned model id, jev-X.Y.Z (never an alias)")
        ] = None,
        dry_run: Annotated[
            bool, typer.Option("--dry-run", help="print the estimate; open nothing, call nothing")
        ] = False,
        configurations: Annotated[
            int, typer.Option(help="configurations this run will evaluate")
        ] = 1,
        accepted_from: Annotated[
            str | None, typer.Option(help="first Form 25 acceptance day, YYYY-MM-DD")
        ] = None,
        accepted_to: Annotated[
            str | None, typer.Option(help="last Form 25 acceptance day, YYYY-MM-DD")
        ] = None,
        limit: Annotated[int | None, typer.Option(help="only the first n rows")] = None,
        drift_gold: Annotated[
            int | None, typer.Option(help="a batch: the gold dataset holding the drift set")
        ] = None,
        drift_baseline_run: Annotated[
            int | None, typer.Option(help="a batch: the frozen configuration's dev run")
        ] = None,
        reversed_order_baseline_run: Annotated[
            int | None,
            typer.Option(help="reversed dev pass: baseline pilot dev run to compare"),
        ] = None,
        spend_holdout: Annotated[
            bool, typer.Option(help="score the sealed pilot period (needs a reason)")
        ] = False,
        holdout_reason: Annotated[str | None, typer.Option(help="why the period is spent")] = None,
    ) -> None:
        """Label one batch with the pinned model (or, with --dry-run, estimate it)."""
        start = _parse_day("--accepted-from", accepted_from, settings)
        end = _parse_day("--accepted-to", accepted_to, settings)
        if limit is not None and limit < 1:
            raise _fail("--limit must be at least 1", USAGE_ERROR)
        if configurations < 1:
            raise _fail("--configurations must be at least 1", USAGE_ERROR)
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        if dry_run:
            try:
                with open_read_only(s) as conn:
                    row = research.get_dataset(conn, dataset)
                    report = job.dry_run(
                        conn,
                        s,
                        dataset,
                        _export_path(s, row),
                        accepted_from=start,
                        accepted_to=end,
                        limit=limit,
                        now=ensure_tz_aware_utc(clock(), field_name="clock()"),
                    )
            except StoreLockedError as exc:
                raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
            except _LABELING_REFUSALS as exc:
                raise _refusal(exc, s) from None
            for line in report.lines():
                typer.echo(line)
            typer.echo(
                "dry run: no run opened, no call made; the estimate covers every row of "
                "the export, an upper bound for the split"
            )
            return
        if model is None:
            raise _fail("--model is required (a pinned jev-X.Y.Z id)", USAGE_ERROR)
        if spend_holdout and _blank_text(holdout_reason):
            raise _fail("--spend-holdout needs a non-blank --holdout-reason", USAGE_ERROR)
        if holdout_reason is not None and not spend_holdout:
            raise _fail("--holdout-reason goes with --spend-holdout", USAGE_ERROR)
        if reversed_order_baseline_run is not None and (
            slug != job.DRIFT_SLUG or split != "dev" or reversed_order_baseline_run < 1
        ):
            raise _fail(
                "--reversed-order-baseline-run needs departure-reason-drift on dev "
                "and a positive baseline run id",
                USAGE_ERROR,
            )
        if reversed_order_baseline_run is not None and (
            limit is not None or start is not None or end is not None
        ):
            raise _fail(
                "--reversed-order-baseline-run cannot use --limit, --accepted-from "
                "or --accepted-to",
                USAGE_ERROR,
            )
        drift_flags = (drift_gold, drift_baseline_run)
        drift: job.DriftProbe | None = None
        if split in job.FRAME_SPLITS:
            if drift_gold is None or drift_baseline_run is None:
                raise _fail(
                    f"a {split!r} batch runs the drift probe first: give --drift-gold and "
                    "--drift-baseline-run",
                    USAGE_ERROR,
                )
            drift = job.DriftProbe(dataset_id=drift_gold, baseline_run_id=drift_baseline_run)
        elif any(v is not None for v in drift_flags):
            raise _fail("--drift-gold and --drift-baseline-run go with a batch split", USAGE_ERROR)
        failure: BaseException | None = None
        result: job.BatchResult | None = None
        opened: list[int] = []
        try:
            with open_for_write(s) as conn:
                schema.init_schema(conn)
                before = _latest_run_id(conn)
                try:
                    result = job.run_batch(
                        conn,
                        s,
                        model_client,
                        slug,
                        dataset,
                        split,
                        model=model,
                        option_set=(
                            REVERSED_OPTION_SET
                            if reversed_order_baseline_run is not None
                            else DEFAULT_OPTION_SET
                        ),
                        drift=drift,
                        reversed_baseline_run_id=reversed_order_baseline_run,
                        flags=ResearchFlags(spend_holdout=spend_holdout),
                        reasons=ResearchReasons(holdout_reason=holdout_reason),
                        configurations=configurations,
                        accepted_from=start,
                        accepted_to=end,
                        limit=limit,
                        run_by=_REGISTERED_BY,
                    )
                except (Exception, KeyboardInterrupt) as exc:
                    # The job already committed each run row before calls. Close a
                    # run left open by Ctrl-C or another failure, then commit that
                    # close on exit from open_for_write. run_batch usually returns
                    # with no transaction open; a close that raises then needs a
                    # fresh one, or open_for_write's rollback hides its error.
                    failure = exc
                    try:
                        opened = _close_open_runs(conn, s, before, _describe(exc))
                    except BaseException:
                        _fresh_transaction(conn)
                        raise
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except Exception as exc:
            raise _fail(_scrubbed(f"failed: {_describe(exc)}", s), ExitCode.FAILED) from None
        if failure is not None:
            if isinstance(failure, KeyboardInterrupt):
                runs = ", ".join(str(r) for r in opened) or "none"
                raise _fail(
                    f"interrupted: run(s) opened and closed failed: {runs}", INTERRUPTED_EXIT
                )
            if opened:
                # A run opened: whatever went wrong after it is a failure, never a refusal.
                runs = ", ".join(str(r) for r in opened)
                raise _fail(
                    _scrubbed(f"failed (run {runs}): {_describe(failure)}", s), ExitCode.FAILED
                )
            if isinstance(failure, _LABELING_REFUSALS):
                raise _refusal(failure, s)
            raise _fail(_scrubbed(f"failed: {_describe(failure)}", s), ExitCode.FAILED)
        assert result is not None
        typer.echo(f"run {result.run_id}: {result.outcome}")
        if result.message:
            typer.echo(f"  {_scrubbed(result.message, s)}")
        if result.inferences_dataset_id is not None:
            typer.echo(f"  inference records: dataset {result.inferences_dataset_id}")
        if result.flip_rate is not None and result.unresolved_share is not None:
            typer.echo(
                f"  flip_rate: {result.flip_rate:.3f}; "
                f"unresolved share: {result.unresolved_share:.3f}"
            )
        if result.packets_refused:
            typer.echo(f"  packets refused (over the token cap): {len(result.packets_refused)}")
        if result.shortlist is not None:
            active = len(result.shortlist.items) - result.shortlist.n_deferred
            typer.echo(
                f"  shortlist: {active} items to review, {result.shortlist.n_deferred} deferred; "
                f"review with `tradepartner research review --run {result.run_id}`"
            )
        if result.outcome in ("ok", "unfinished"):
            return
        raise typer.Exit(ExitCode.FAILED if result.outcome == "failed" else USAGE_ERROR)

    paper_app = typer.Typer(no_args_is_help=True, help="Paper trading (Phase 4).")
    app.add_typer(paper_app, name="paper", rich_help_panel=_PANEL_BY_COMMAND["paper"])

    def paper_settings(reason: str | None = None) -> Settings:
        """Settings for a `paper` command, after its usage checks: a blank
        `--reason` exits 2 and a missing store 1, before any broker is built."""
        if reason is not None and _blank_text(reason):
            raise _fail("--reason must be non-blank", USAGE_ERROR)
        s = settings()
        if (absent := _store_missing(s)) is not None:
            raise absent
        return s

    def paper_schema_gate(
        s: Settings, *, read_only: bool = False, lots_reconcile: bool = False
    ) -> None:
        """Migrate or refuse after option validation, before journal or broker work."""
        if not read_only:
            _paper_call(s, lambda: store_migrate.migrate(s))
            return

        def read_version() -> int | None:
            with open_read_only(s) as conn:
                return schema.stored_version(conn)

        refusal_exit: ExitCode | LotsReconcileExit
        if lots_reconcile:
            try:
                version = read_version()
            except StoreLockedError as exc:
                raise _fail(
                    _scrubbed(f"refused: locked: store busy: {exc}", s),
                    LOTS_RECONCILE_REFUSAL_EXIT["locked"],
                ) from None
            refusal_exit = LOTS_RECONCILE_REFUSAL_EXIT["schema_version"]
        else:
            version = _paper_call(s, read_version)
            refusal_exit = PAPER_REFUSAL_EXIT["refused"]
        if version == schema.CURRENT_SCHEMA_VERSION:
            return
        if version is not None and version > schema.CURRENT_SCHEMA_VERSION:
            message = (
                f"store at schema {version} is newer than this code "
                f"({schema.CURRENT_SCHEMA_VERSION}): update the code"
            )
        else:
            found = "no schema" if version is None else f"schema {version}"
            message = (
                f"store at {found}, code at {schema.CURRENT_SCHEMA_VERSION}: "
                "run `tradepartner ingest` or a paper write command to migrate"
            )
        raise _fail(_scrubbed(message, s), refusal_exit)

    def write_chunk(s: Settings) -> window.Connect:
        return lambda: open_for_write(s)

    @paper_app.command("start")
    def paper_start(
        hypothesis: Annotated[str, typer.Option(help="the registered hypothesis slug")],
        book: Annotated[str | None, _BOOK_OPTION] = None,
        now: Annotated[
            bool, typer.Option("--now", help="start the sandbox book from the latest close")
        ] = False,
    ) -> None:
        """Open a paper window for a signed-off hypothesis in the book (spec req 14)."""
        chosen = _checked_book(book, settings)
        s = paper_settings()
        paper_schema_gate(s)
        bk = _resolve_book(s, chosen)
        if now and bk != "sandbox":
            raise _fail("--now is only for book 'sandbox' on a marked temp copy", USAGE_ERROR)
        result = _paper_call(
            s,
            lambda: window.start(
                s,
                lambda: open_read_only(s),
                broker(s, clock, bk),
                clock,
                hypothesis,
                book_id=bk,
                now=now,
            ),
        )
        opened = result.window
        _echo_scrubbed(
            f"paper start: window {opened.window_id} open for {hypothesis!r}; first rebalance "
            f"{opened.first_rebalance_session}; starting equity {opened.starting_equity:.2f}",
            s,
        )
        if result.abandoned_note is not None:
            _echo_scrubbed(f"after an abandoned window: {result.abandoned_note}", s)

    @paper_app.command("stop")
    def paper_stop(
        reason: Annotated[str, _REASON_OPTION],
        book: Annotated[str | None, _BOOK_OPTION] = None,
    ) -> None:
        """Request the book's window's stop, or close it once the stop run is done
        (req 14)."""
        chosen = _checked_book(book, settings)
        s = paper_settings(reason)
        paper_schema_gate(s)
        bk = _resolve_book(s, chosen)
        result = _paper_call(
            s,
            lambda: window.stop(s, write_chunk(s), broker(s, clock, bk), clock, reason, book_id=bk),
        )
        _echo_scrubbed(
            f"paper stop: {result.state}; reconciliation {_fmt(result.reconciliation_id)}; "
            f"residues {result.residues_json or '-'}",
            s,
        )

    @paper_app.command("run")
    def paper_run_(book: Annotated[str | None, _BOOK_OPTION] = None) -> None:
        """The tracking run on the clock's session for the book, or with no `--book`
        for every book with an open window (spec req 7; the scheduler's job)."""
        chosen = _checked_book(book, settings)
        s = _writer_settings(paper_settings())
        try:
            paper_schema_gate(s)
        except (Exception, typer.Exit):
            heartbeat.ping(s, "paper", ok=False)
            raise
        try:
            _resolve_book(s, chosen)  # the sandbox/marker refusal, before any run or broker
        except typer.Exit:
            heartbeat.ping(s, "paper", ok=False)
            raise
        if chosen is None:
            try:
                runs = paper_run.every_book_run(
                    s, write_chunk(s), lambda b: broker(s, clock, b), clock
                )
            except Exception as exc:
                heartbeat.ping(s, "paper", ok=False)
                failure = _fail(
                    _scrubbed(f"paper run: failed: {_describe_failure(exc, scheduled=True)}", s),
                    ExitCode.FAILED,
                )
                _echo_traceback(exc, s)
                raise failure from exc
            for entry in runs:
                # The line before books for `paper.book_id` alone; any other book is named.
                alone = len(runs) == 1 and entry.book_id == s.paper.book_id
                prefix = "paper run" if alone else f"paper run: book {entry.book_id}"
                if entry.outcome is None:
                    assert entry.error is not None
                    if isinstance(entry.error, SystemExit):
                        said = entry.error.code
                        detail = f"exited {entry.exit_code}" + (
                            f": {said}" if isinstance(said, str) else ""
                        )
                    else:
                        detail = f"failed: {_describe_failure(entry.error, scheduled=True)}"
                    typer.echo(_scrubbed(f"{prefix}: {detail}", s), err=True)
                    if not isinstance(entry.error, SystemExit):
                        _echo_traceback(entry.error, s)
                    continue
                _run_lines(prefix, entry.outcome, s)
            codes = [entry.exit_code for entry in runs]
            # Off-Mac dead-man's switch (#2155): green only when every open-window book is
            # healthy; a halted book keeps it red until resumed (#2179).
            heartbeat.ping(s, "paper", ok=all(entry.healthy for entry in runs))
            if WRITE_FAILED_EXIT_CODE in codes:
                raise typer.Exit(WRITE_FAILED_EXIT_CODE)
            if any(codes):
                raise typer.Exit(CRASH_EXIT_CODE)
            return
        try:
            outcome = paper_run.tracking_run(
                s, write_chunk(s), broker(s, clock, chosen), clock, book_id=chosen
            )
        except SystemExit:  # the write-failure exit (3) passes through, with a /fail ping
            heartbeat.ping(s, "paper", ok=False)
            raise
        except Exception as exc:
            heartbeat.ping(s, "paper", ok=False)
            failure = _fail(
                _scrubbed(f"paper run: failed: {_describe_failure(exc, scheduled=True)}", s),
                ExitCode.FAILED,
            )
            _echo_traceback(exc, s)
            raise failure from exc
        _run_lines("paper run", outcome, s)
        if not outcome.healthy:
            # A `--book` run only ever turns the check red: it cannot see the other
            # books, so only the scheduled every-book run may ping OK (#2179).
            heartbeat.ping(s, "paper", ok=False)
        if outcome.exit_code:
            raise typer.Exit(outcome.exit_code)

    @paper_app.command("reconcile")
    def paper_reconcile(book: Annotated[str | None, _BOOK_OPTION] = None) -> None:
        """Reconcile the book's journal with its broker now (spec req 6)."""
        chosen = _checked_book(book, settings)
        s = paper_settings()
        paper_schema_gate(s)
        bk = _resolve_book(s, chosen)
        result = _paper_call(
            s,
            lambda: reconcile_run.reconcile_command(
                s, write_chunk(s), broker(s, clock, bk), clock, book_id=bk
            ),
        )
        _echo_scrubbed(f"paper reconcile: {result.status}; {result.mismatches_json}", s)
        if result.status == RECONCILE_FILLS_LAGGING:
            # #2996: the lag itself halts nothing (a break beside it still does);
            # a collector journals the fills, then reconciles.
            typer.echo(
                "paper reconcile: the broker filled orders the journal has not collected "
                "yet; `paper resume` (or the next `paper run`) collects them and reconciles",
                err=True,
            )
        if result.status not in (RECONCILE_OK, RECONCILE_BREAKS):
            raise typer.Exit(CRASH_EXIT_CODE)

    @paper_app.command("kill")
    def paper_kill(
        reason: Annotated[str, _REASON_OPTION],
        book: Annotated[str | None, _BOOK_OPTION] = None,
        every_book: Annotated[
            bool,
            typer.Option("--all", help="every book with an open window", allow_from_autoenv=False),
        ] = False,
    ) -> None:
        """Engage the book's kill switch, or `--all` books' (spec req 5; ADR 0017
        B.5); takes no run lock."""
        chosen = _checked_book(book, settings)
        if every_book and chosen is not None:
            raise _fail("--all and --book cannot be combined", USAGE_ERROR)
        if _blank_text(reason):
            raise _fail("--reason must be non-blank", USAGE_ERROR)
        s = settings()
        if not Path(s.store.path).is_file():
            raise _fail(
                f"refused: no_window: no store at {s.store.path}, so no paper window is open; "
                "kill switch NOT engaged (check the working directory or STORE__PATH)",
                PAPER_REFUSAL_EXIT["no_window"],
            )
        writer_s = _writer_settings(s)

        def waiting_line(holder: str) -> None:
            typer.echo(
                "paper kill: kill switch NOT engaged yet: store busy "
                f"(held by {holder}), waiting up to "
                f"{writer_s.store.lock_retry_seconds} s",
                err=True,
            )

        def kill_one(target: str, *, already_announced: bool = False) -> int:
            """`window.kill`, a busy store made plain: nothing is engaged, say so (#2178).
            The waiting line comes from the store's own first lock retry
            (`on_wait`), once per book; no other connection is ever opened."""
            announced = [already_announced]

            def announce(message: str) -> None:
                if not announced[0]:
                    waiting_line(_lock_holder(message))
                    announced[0] = True

            try:
                return window.kill(s, clock, reason, book_id=target, on_wait=announce)
            except StoreLockedError as exc:
                raise window.KillWriteFailed(
                    "kill switch NOT engaged: store busy "
                    f"(held by {_lock_holder(exc)}); retry, or stop the reader"
                ) from exc
            except window.KillWriteFailed as exc:
                if not _STORE_LOCKED_RE.search(str(exc)):
                    raise
                raise window.KillWriteFailed(
                    "kill switch NOT engaged: store busy "
                    f"(held by {_lock_holder(exc)}); retry, or stop the reader"
                ) from exc

        if not every_book:
            bk = _resolve_book(s, chosen)
            event_id = _paper_call(s, lambda: kill_one(bk))
            _echo_scrubbed(f"paper kill: engaged (kill_switch event {event_id})", s)
            return
        listing_waited = [False]

        def listing_notice(message: str) -> None:
            waiting_line(_lock_holder(message))
            listing_waited[0] = True

        books = _paper_call(s, lambda: paper_run.open_books(writer_s, on_wait=listing_notice))
        if not books:
            raise _fail(
                "refused: no_window: no book has an open window", PAPER_REFUSAL_EXIT["no_window"]
            )
        codes: list[int] = []

        def kill_book(target: str) -> Callable[[], int]:
            announced = listing_waited[0] and target == books[0]
            return lambda: kill_one(target, already_announced=announced)

        for each in books:
            try:
                event_id = _paper_call(s, kill_book(each))
            except typer.Exit as failed:
                typer.echo(f"paper kill: book {each}: NOT engaged (above)", err=True)
                codes.append(failed.exit_code)
                continue
            _echo_scrubbed(f"paper kill: book {each}: engaged (kill_switch event {event_id})", s)
        if codes:
            raise typer.Exit(
                WRITE_FAILED_EXIT_CODE if WRITE_FAILED_EXIT_CODE in codes else codes[0]
            )

    @paper_app.command("resume")
    def paper_resume_(
        reason: Annotated[str, _REASON_OPTION],
        book: Annotated[str | None, _BOOK_OPTION] = None,
        accept_broker_fills: Annotated[
            bool, typer.Option("--accept-broker-fills", help="settle lagging fills (req 8)")
        ] = False,
        accept_rejections_flag: Annotated[
            bool,
            typer.Option(
                "--accept-rejections",
                help="accept rejection-cap verdicts (req 5)",
                allow_from_autoenv=False,
            ),
        ] = False,
        accept_fill_band_flag: Annotated[
            bool,
            typer.Option(
                "--accept-fill-band",
                help="release past a checked fill_price_outside_band fault (#3130)",
                allow_from_autoenv=False,
            ),
        ] = False,
        accept_fill_mismatch_flag: Annotated[
            bool,
            typer.Option(
                "--accept-fill-mismatch",
                help=(
                    "release past a checked fill_mismatch halt, for the fill ids it names (T400)"
                ),
                allow_from_autoenv=False,
            ),
        ] = False,
    ) -> None:
        """Settle, collect, reconcile and release the book's kill switch (spec req 5)."""
        chosen = _checked_book(book, settings)
        s = paper_settings(reason)
        paper_schema_gate(s)
        bk = _resolve_book(s, chosen)
        outcome = _paper_call(
            s,
            lambda: paper_resume.resume(
                s,
                write_chunk(s),
                broker(s, clock, bk),
                clock,
                reason,
                accept_broker_fills,
                accept_rejections=accept_rejections_flag,
                accept_fill_band=accept_fill_band_flag,
                accept_fill_mismatch=accept_fill_mismatch_flag,
                book_id=bk,
            ),
        )
        lines = [
            f"paper resume: {outcome.status} (resume {_fmt(outcome.resume_id)}, reconciliation "
            f"{_fmt(outcome.reconciliation_id)}, released {_fmt(outcome.released_event_id)})",
            *(f"  reason: {r}" for r in outcome.reasons),
            *(f"  crashed run {r}" for r in outcome.crashed_runs),
            *(f"  settled {o}: {how}" for o, how in outcome.settled),
            *(f"  synthetic fill for {o}" for o in outcome.synthetic_fills),
            *(f"  fill {o}: {price}" for o, price in outcome.fill_prices),
            *(f"  warning: {warning}" for warning in outcome.fill_warnings),
            *(f"  accepted {a}" for a in outcome.accepted_rejections),
            *(f"  accepted fill band: {a}" for a in outcome.accepted_fill_band),
            *(f"  accepted fill mismatch: {a}" for a in outcome.accepted_fill_mismatch),
        ]
        for line in lines:
            _echo_scrubbed(line, s)
        if outcome.status == paper_resume.NO_WINDOW:
            raise typer.Exit(PAPER_REFUSAL_EXIT["no_window"])
        if outcome.status == paper_resume.REFUSED:
            raise typer.Exit(PAPER_REFUSAL_EXIT["refused"])

    @paper_app.command("report")
    def paper_report_(book: Annotated[str | None, _BOOK_OPTION] = None) -> None:
        """Open the book's tracking trial and compare paper with it (spec req 10)."""
        chosen = _checked_book(book, settings)
        s = paper_settings()
        paper_schema_gate(s, read_only=True)

        def run_report() -> paper_report.Report | str:
            try:
                return paper_report.report(s, lambda: open_read_only(s), chosen)
            except paper_report.NothingToCompareYet as exc:
                return str(exc)  # a plain message, not a failure (#1923)

        result = _paper_call(s, run_report)
        if isinstance(result, str):
            _echo_scrubbed(result, s)
            return
        comparison, row = result.comparison, result.paper_report
        lines = [
            f"paper report: trial {row.trial_id} through {row.through_session}; rule "
            f"{comparison.tracking_rule}, k {comparison.tracking_k:g}; "
            + ("passed" if comparison.passed else f"failed at {comparison.failing_period}"),
            *(
                f"  {m.rebalance_session}: raw {m.raw:.6f} dividend {m.dividend_term:.6f} "
                f"fill {m.fill_timing_term:.6f} residual {m.residual:.6f} residue "
                f"{m.residue_term:.6f} cost {m.modelled_cost:.6f}"
                f"{' excluded' if m.excluded else ''}{' missed' if m.missed else ''}"
                f"{' override' if m.override else ''} {'pass' if m.passed else 'FAIL'}"
                + (
                    f" (residue untradable: {', '.join(m.residue_untradable)})"
                    if m.residue_untradable
                    else ""
                )
                + (
                    f" (residue trued up: {', '.join(m.residue_trued_up)})"
                    if m.residue_trued_up
                    else ""
                )
                for m in comparison.periods
            ),
            *(result.fidelity.report_lines if result.fidelity is not None else ()),
            *(
                f"  target {t.rebalance_session} {t.security_id}: paper "
                f"{_fmt(t.paper_weight)} trial {_fmt(t.trial_weight)} ({t.difference})"
                for t in result.targets.rows
            ),
            *paper_slippage.slippage_report_lines(result.slippage, result.slippage_note),
            *(
                f"  {m.rebalance_session}: {m.short_report_line}"
                for m in comparison.periods
                if m.short_report_line is not None
            ),
            *([f"paper report: {result.window_note}"] if result.window_note else []),
        ]
        for line in lines:
            _echo_scrubbed(line, s)

    @paper_app.command("cost")
    def paper_cost(
        book: Annotated[str | None, _BOOK_OPTION] = None,
        window_id: Annotated[
            int | None,
            typer.Option(
                "--window",
                help="the window to measure (default the book's latest)",
                allow_from_autoenv=False,
            ),
        ] = None,
        through: Annotated[
            str | None,
            typer.Option(
                "--through",
                help="read only what was known at this session's close, YYYY-MM-DD",
                allow_from_autoenv=False,
            ),
        ] = None,
    ) -> None:
        """The book's measured per-side cost against the open, from its own orders and
        fills (paper spec amendment 2026-11-07 #3118 item 3); read-only."""
        chosen = _checked_book(book, settings)
        last = _parse_day("--through", through, settings)
        if last is not None and not _is_session(last):
            raise _fail(f"--through must be an XNYS session, got {through}", USAGE_ERROR)
        s = paper_settings()
        paper_schema_gate(s, read_only=True)
        book_id = chosen if chosen is not None else s.paper.book_id

        def read() -> tuple[int, datetime, paper_slippage.MeasuredCost]:
            with open_read_only(s) as conn:
                now = ensure_tz_aware_utc(clock(), field_name="clock()")
                cutoff = now if last is None else min(_session_close(last), now)
                if window_id is None:
                    latest = journal.latest_window(conn, book_id)
                    if latest is None or latest.window_id is None:
                        raise window.WindowCommandRefused(
                            window.NO_WINDOW, f"no window for book {book_id!r}"
                        )
                    target = latest.window_id
                else:
                    owner = paper_slippage.window_book(conn, window_id)
                    if owner is None:
                        raise window.WindowCommandRefused(
                            window.NO_WINDOW, f"no window {window_id}"
                        )
                    if owner != book_id:
                        raise window.WindowCommandRefused(
                            "other_book", f"window {window_id} is book {owner!r}, not {book_id!r}"
                        )
                    target = window_id
                return target, cutoff, paper_slippage.window_cost(conn, target, cutoff)

        target, cutoff, cost = _paper_call(s, read)
        for line in _cost_lines(book_id, target, cutoff, cost):
            _echo_scrubbed(line, s)

    @paper_app.command("check")
    def paper_check_(
        book: Annotated[str | None, _BOOK_OPTION] = None,
        verbose: Annotated[
            bool,
            typer.Option(
                "--verbose",
                help="also print each check's query and every session date",
                allow_from_autoenv=False,
            ),
        ] = False,
    ) -> None:
        """The book's four exit-criteria checks; exit 0 only when all pass (req 15)."""
        chosen = _checked_book(book, settings)
        s = paper_settings()
        paper_schema_gate(s, read_only=True)

        def run_check() -> list[paper_check.CheckLine]:
            with open_read_only(s) as conn:
                return paper_check.check(conn, s, chosen)

        lines = _paper_call(s, run_check)
        for line in lines:
            verdict = "PASS" if line.passed else "FAIL"
            if verbose:
                _echo_scrubbed(f"{verdict} {line.name}: {line.detail} (query: {line.query})", s)
            else:
                _echo_scrubbed(f"{verdict} {line.name}: {line.short or line.detail}", s)
        if not all(line.passed for line in lines):
            raise typer.Exit(CRASH_EXIT_CODE)

    @paper_app.command("shakedown")
    def paper_shakedown_(
        verbose: Annotated[
            bool,
            typer.Option(
                "--verbose",
                help="also print each line's rows, query and thresholds",
                allow_from_autoenv=False,
            ),
        ] = False,
    ) -> None:
        """The machine-readiness gate's seven lines over every book; exit 0 only when
        all pass (ADR 0017 part E; spec req 15 as amended 2026-10-09). Read-only."""
        s = paper_settings()
        paper_schema_gate(s, read_only=True)
        now = ensure_tz_aware_utc(clock(), field_name="clock()")

        def run_shakedown() -> paper_shakedown.Shakedown | None:
            with open_read_only(s) as conn:
                try:
                    return paper_shakedown.shakedown(conn, s, now=now)
                except ValueError:
                    if registry.shakedown_span(conn, now=now) is None:
                        return None
                    raise

        result = _paper_call(s, run_shakedown)
        if result is None:
            # not a crash: the span just has not been opened (exit code unchanged)
            _echo_scrubbed(
                "failed: ValueError: no shakedown_span decision: open the span with "
                "`tradepartner decision shakedown-span --sessions N --order-sessions M --reason`"
                if verbose
                else "paper shakedown: no shakedown span is open yet. Open one with "
                "`tradepartner decision shakedown-span --sessions N --order-sessions M "
                "--reason ...` (see the shakedown runbook).",
                s,
            )
            raise typer.Exit(CRASH_EXIT_CODE)
        for line in result.lines:
            verdict = "PASS" if line.passed else "FAIL"
            extra = (
                f" (rows: {line.rows}; query: {line.query}; thresholds: {line.thresholds})"
                if verbose
                else ""
            )
            _echo_scrubbed(f"{verdict} {line.name}: {line.detail}{extra}", s)
        if not result.passed:
            raise typer.Exit(CRASH_EXIT_CODE)

    @paper_app.command("status")
    def paper_status(
        book: Annotated[str | None, _BOOK_OPTION] = None,
        every_book: Annotated[
            bool,
            typer.Option("--all", help="one summary line per book", allow_from_autoenv=False),
        ] = False,
    ) -> None:
        """The operations page's numbers (spec req 12) for one book, or `--all`
        books' summary rows; read-only."""
        chosen = _checked_book(book, settings)
        if every_book and chosen is not None:
            raise _fail("--all and --book cannot be combined", USAGE_ERROR)
        s = paper_settings()
        paper_schema_gate(s, read_only=True)
        if every_book:

            def read_all() -> (
                tuple[
                    tuple[ops.BookSummary, ...],
                    ops.OwnerQueue,
                    tuple[ops.OverdueDelisting, ...],
                    ops.EdgarAge | None,
                    datetime,
                ]
                | str
            ):
                with open_read_only(s) as conn:
                    try:
                        now = ensure_tz_aware_utc(clock(), field_name="clock()")
                        summaries = ops.book_summaries(conn, s, now=now)
                        queue = ops.owner_queue(conn, s, now)
                        return (
                            summaries,
                            queue,
                            ops.overdue_delisting_cash(conn),
                            ops.edgar_age(conn, s, now),
                            now,
                        )
                    except schema.SchemaVersionError as exc:
                        return str(exc)

            result = _paper_call(s, read_all)
            if isinstance(result, str):  # the journal predates version 17
                _echo_scrubbed(f"paper status: {result}", s)
                raise typer.Exit(PAPER_REFUSAL_EXIT["refused"])
            summaries, queue, overdue, edgar, now = result
            items = queue.items
            overdue_lines = _overdue_delisting_lines(overdue)
            edgar_lines = _edgar_age_lines(edgar)
            # the open span's progress (#2298): not a problem, so not an item
            progress_lines = [queue.shakedown_progress] if queue.shakedown_progress else []
            if not summaries:  # no window yet: nothing to lead with
                for line in (
                    *_summary_lines(summaries, now),
                    *overdue_lines,
                    *edgar_lines,
                    *_waiting_lines(items),
                    *progress_lines,
                ):
                    _echo_scrubbed(line, s)
                return
            exam_lines = _paper_call(
                s,
                lambda: _exam_status_lines(
                    s, [row.window for row in summaries], now, per_book=True
                ),
            )
            for line in (
                *_book_first_lines(summaries, items, now, overdue),
                *_waiting_lines(items),
                *progress_lines,
                *overdue_lines,
                *edgar_lines,
                *_summary_lines(summaries, now),
                *exam_lines,
            ):
                _echo_scrubbed(line, s)
            return

        def read() -> tuple[ops.OpsData, paper_slippage.Slippage | None]:
            with open_read_only(s) as conn:
                page = ops.page_data(
                    conn, s, chosen, now=ensure_tz_aware_utc(clock(), field_name="clock()")
                )
                window_id = page.window.window_id if page.window is not None else None
                if window_id is None or page.journal_outdated is not None:
                    return page, None
                return page, paper_slippage.window_slippage(
                    conn,
                    window_id,
                    ensure_tz_aware_utc(clock(), field_name="clock()"),
                    sessions=s.paper.status_slippage_sessions,
                )

        data, fill_slippage = _paper_call(s, read)

        def short_values() -> tuple[float | None, float] | None:
            if data.window is None or data.journal_outdated is not None:
                return None
            try:
                frozen = json.loads(data.window.frozen_json)
            except json.JSONDecodeError:
                return None  # pre-existing long status remains readable
            if not isinstance(frozen, dict):
                return None
            if frozen.get("portfolio.side", "long_only") != "long_short":
                return None
            assert data.window.window_id is not None
            with open_read_only(s) as conn:
                rows = journal.positions_daily_for(conn, data.window.window_id)
            last_session = max((r.session for r in rows), default=None)
            ledger_value = -sum(
                r.value or 0.0
                for r in rows
                if r.session == last_session and r.position_side == "short"
            )
            try:
                broker_value = broker(s, clock, data.book_id).account().short_market_value
            except Exception:
                broker_value = None  # diagnostics still print when the broker is unavailable
            return broker_value, ledger_value

        values = _paper_call(s, short_values)
        for line in _status_lines(data, chosen, fill_slippage, values):
            _echo_scrubbed(line, s)
        if data.window is not None and data.journal_outdated is None:
            shown = data.window
            for line in _paper_call(
                s,
                lambda: _exam_status_lines(
                    s, [shown], ensure_tz_aware_utc(clock(), field_name="clock()"), per_book=False
                ),
            ):
                _echo_scrubbed(line, s)
        if data.journal_outdated is not None:
            raise typer.Exit(PAPER_REFUSAL_EXIT["refused"])

    @paper_app.command("abandon")
    def paper_abandon(
        reason: Annotated[str, _REASON_OPTION],
        book: Annotated[str | None, _BOOK_OPTION] = None,
    ) -> None:
        """End the book's window without flattening, owner-only (#247 Q13)."""
        chosen = _checked_book(book, settings)
        s = paper_settings(reason)
        paper_schema_gate(s)
        bk = _resolve_book(s, chosen)
        result = _paper_call(
            s,
            lambda: window.abandon(
                s, write_chunk(s), broker(s, clock, bk), clock, reason, book_id=bk
            ),
        )
        _echo_scrubbed(
            f"paper abandon: abandoned; reconciliation {result.reconciliation_id} "
            f"{result.reconciliation_status}; residues {result.residues_json}",
            s,
        )

    @paper_app.command("override")
    def paper_override(
        kind: Annotated[str, typer.Option(help="exclude_name, keep_name or engage_kill_switch")],
        reason: Annotated[str, _REASON_OPTION],
        session: Annotated[
            str | None, typer.Option("--session", help="the rebalance session, YYYY-MM-DD")
        ] = None,
        name: Annotated[str | None, typer.Option(help="the security_id")] = None,
        book: Annotated[str | None, _BOOK_OPTION] = None,
    ) -> None:
        """Append an override to the book's window through the override page's
        writer (spec req 9)."""
        day = _parse_day("--session", session, settings)
        chosen = _checked_book(book, settings)
        s = paper_settings(reason)
        if kind != "engage_kill_switch":
            paper_schema_gate(s)
        bk = _resolve_book(s, chosen)
        cadence_out: list[Cadence | None] = []
        override_id = _paper_call(
            s,
            lambda: window.override(
                s, clock, kind, day, name, reason, book_id=bk, cadence_out=cadence_out
            ),
        )
        _echo_scrubbed(f"paper override: override {override_id} written ({kind})", s)
        if kind == "exclude_name" and cadence_out == ["daily"]:
            _echo_scrubbed(
                "warning: daily book exclude_name override takes effect at the next "
                "session's run after its rebalance session",
                s,
            )

    @paper_app.command("settle")
    def paper_settle(
        order: Annotated[
            list[str],
            typer.Option(
                "--order", help="the order's client_order_id, once", allow_from_autoenv=False
            ),
        ],
        reason: Annotated[str, _REASON_OPTION],
        book: Annotated[str | None, _BOOK_OPTION] = None,
    ) -> None:
        """Settle one order of the book's that no collector can close, owner-only
        (spec req 17)."""
        if len(order) != 1:
            raise _fail("--order is given exactly once", USAGE_ERROR)
        if _blank_text(order[0]):
            raise _fail("--order must be non-blank", USAGE_ERROR)
        (client_order_id,) = order
        chosen = _checked_book(book, settings)
        s = paper_settings(reason)
        paper_schema_gate(s)
        bk = _resolve_book(s, chosen)
        result = _paper_call(
            s,
            lambda: window.settle_order(
                s, write_chunk(s), broker(s, clock, bk), clock, client_order_id, reason, book_id=bk
            ),
        )
        _echo_scrubbed(
            f"paper settle: {result.client_order_id} settled (override {result.override_id}, "
            f"at {_fmt(result.known_at)}{', reset' if result.reset else ''})",
            s,
        )

    @paper_app.command("true-up")
    def paper_true_up_(
        reason: Annotated[str, _REASON_OPTION],
        break_id: Annotated[
            list[str] | None,
            typer.Option("--break", help="the open break's id, once", allow_from_autoenv=False),
        ] = None,
        book: Annotated[str | None, _BOOK_OPTION] = None,
        reverse: Annotated[
            list[str] | None,
            typer.Option("--reverse", help="the trued-up break's id", allow_from_autoenv=False),
        ] = None,
    ) -> None:
        """Adopt the broker's figures for one open reconciliation break, owner-only
        (paper spec amendment 2026-10-26 #2266, item 9)."""
        if reverse is not None:
            if break_id:
                raise _fail("--reverse and --break are mutually exclusive", USAGE_ERROR)
            if len(reverse) != 1:
                raise _fail("--reverse is given exactly once", USAGE_ERROR)
            if _blank_text(reverse[0]):
                raise _fail("--reverse must be non-blank", USAGE_ERROR)
            (chosen_break,) = reverse
        else:
            if break_id is None or len(break_id) != 1:
                raise _fail("--break is given exactly once", USAGE_ERROR)
            if _blank_text(break_id[0]):
                raise _fail("--break must be non-blank", USAGE_ERROR)
            (chosen_break,) = break_id
        chosen = _checked_book(book, settings)
        s = paper_settings(reason)
        paper_schema_gate(s)
        bk = _resolve_book(s, chosen)
        result = _paper_call(
            s,
            lambda: (paper_true_up.reverse if reverse is not None else paper_true_up.true_up)(
                s, write_chunk(s), broker(s, clock, bk), clock, chosen_break, reason, book_id=bk
            ),
        )
        action = "reopened" if reverse is not None else "trued up"
        _echo_scrubbed(
            f"paper true-up: {result.break_id} {action} (event {result.event_id}, "
            f"adjustments {', '.join(str(i) for i in result.adjustment_ids) or 'none'}, "
            f"at {_fmt(result.known_at)})",
            s,
        )

    @paper_app.command("lots-reconcile")
    def lots_reconcile_(
        export: Annotated[
            Path,
            typer.Option(
                help="the broker's realised-gains or 1099-B export",
                exists=True,
                dir_okay=False,
                readable=True,
            ),
        ],
        tax_year: Annotated[int, typer.Option(help="the tax year the export covers")],
        book: Annotated[str | None, _BOOK_OPTION] = None,
    ) -> None:
        """Compare a broker 1099-B export with the lot ledger; writes nothing."""
        chosen = _checked_book(book, settings)
        s = settings()

        def refuse(code: str, message: str) -> typer.Exit:
            return _fail(_scrubbed(f"refused: {message}", s), LOTS_RECONCILE_REFUSAL_EXIT[code])

        if not Path(s.store.path).exists():
            raise refuse("no_store", f"no store at {s.store.path}")
        paper_schema_gate(s, read_only=True, lots_reconcile=True)
        try:
            rows = parse_export(export)
        except UnknownExportFormat as exc:
            raise refuse("unknown_export_format", str(exc)) from None
        try:
            with open_read_only(s) as conn:
                ledger = _read_ledger_set(conn, tax_year, chosen or s.paper.book_id)
        except StoreLockedError as exc:
            raise refuse("locked", f"locked: store busy: {exc}") from None
        except _LotsRefused as exc:
            raise refuse(exc.code, str(exc)) from None

        def echo(line: str) -> None:
            typer.echo(_scrubbed(line, s))

        echo(
            f"lots-reconcile: tax year {tax_year}, the ledger of window {ledger.window_id} "
            f"(started {ledger.window_started}); the store holds one window's rebuild"
        )
        if ledger.other_windows:
            names = ", ".join(str(w) for w in ledger.other_windows)
            echo(
                f"scope: tax year {tax_year} also reaches window(s) {names}, whose "
                "disposals the store no longer holds and are not compared"
            )
        disposals = [d for d in ledger.disposals if d.tax_year == tax_year]
        if not disposals:
            raise refuse(
                "no_disposals",
                f"no_disposals: the ledger has no disposal in tax year {tax_year}",
            )
        in_year = [r for r in rows if r.trade_date.year == tax_year]
        if skipped := len(rows) - len(in_year):
            echo(f"export rows outside tax year {tax_year}, not compared: {skipped}")
        report = lots_reconcile.compare(in_year, disposals, ledger.lots, ledger.flags)
        for line in _lots_report_lines(report, ledger):
            echo(line)
        if not report.clean:
            raise typer.Exit(LOTS_RECONCILE_DIFFERENCE_EXIT)

    @app.command("index-check", rich_help_panel=_PANEL_BY_COMMAND["index-check"])
    def index_check_(
        start: Annotated[
            str | None, typer.Option(help="first month, YYYY-MM (default: index_check.start_month)")
        ] = None,
        end: Annotated[
            str | None, typer.Option(help="last month, YYYY-MM (default: index_check.end_month)")
        ] = None,
        out: Annotated[
            Path | None, typer.Option(help="also write the masked report as JSON to this path")
        ] = None,
    ) -> None:
        """The known-answer index check: the whole universe against RSP and SPY (#1598).

        Never a trial: it opens no handle, writes no store, and months after the protected
        edge print gaps only."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            report = idx.run_index_check(s, now=clock(), start=start, end=end)
        except idx.IndexCheckRefused as exc:
            raise _fail(_scrubbed(str(exc), s), USAGE_ERROR) from None
        except idx.IndexCheckFailed as exc:
            raise _fail(_scrubbed(f"index-check failed: {exc}", s), ExitCode.FAILED) from None
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        except duckdb.Error as exc:
            raise _fail(
                _scrubbed(f"index-check failed: {type(exc).__name__}: {exc}", s), ExitCode.FAILED
            ) from None
        version = _code_version_text()
        for line in _index_check_lines(report, version):
            typer.echo(_scrubbed(line, s))
        if out is not None:
            payload = idx.report_dict(report)
            payload["header"]["code_version"] = version
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    @app.command("identity-check", rich_help_panel=_PANEL_BY_COMMAND["identity-check"])
    def identity_check_(
        history: Annotated[
            list[str] | None, typer.Option(help="check only this history id (repeatable)")
        ] = None,
    ) -> None:
        """The identity answer key against a store, read-only (#3275, ADR 0029).

        Runs each hard security history of the key through the resolver and the
        listing ends, prints a miss per fact with its citation, and exits 1 on any
        miss (2 when it cannot run). Check only: it writes nothing, and no universe,
        signal, backtest or research path reads the key."""
        from tradepartner import health_identity_check as ic_

        s = settings()
        if not Path(s.store.path).exists():
            raise _fail(_scrubbed(f"no store at {s.store.path}", s), USAGE_ERROR)
        at = ensure_tz_aware_utc(clock(), field_name="clock()")
        try:
            histories = ic_.load_answer_key(at.date())
        except ic_.AnswerKeyError as exc:
            raise _fail(
                _scrubbed(f"identity-check: the key is refused: {exc}", s), ExitCode.FAILED
            ) from None
        if history:
            known = {h.id for h in histories}
            if unknown := sorted(set(history) - known):
                raise _input_fail(
                    f"unknown history id(s): {unknown}; known: {sorted(known)}", settings
                )
            histories = tuple(h for h in histories if h.id in set(history))
        try:
            with open_read_only(s) as conn:
                report = ic_.check(conn, s, histories, at)
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), USAGE_ERROR) from None
        except duckdb.Error as exc:
            raise _fail(
                _scrubbed(f"identity-check failed: {type(exc).__name__}: {exc}", s), USAGE_ERROR
            ) from None
        for line in ic_.report_lines(report, s.store.path):
            typer.echo(_scrubbed(line, s))
        if report.misses:
            raise typer.Exit(ExitCode.FAILED)

    @app.command("close-gap", rich_help_panel=_PANEL_BY_COMMAND["close-gap"])
    def close_gap_(
        reference: Annotated[
            Path, typer.Option(help="CSV of the official closes: columns session,close")
        ],
        symbol: Annotated[str, typer.Option(help="benchmark symbol (BENCH:<symbol>)")] = "SPY",
    ) -> None:
        """Stored daily closes against official closes for a benchmark (#3077).

        Read-only. Prints every session off by more than `index_check.max_close_gap`
        (a missing stored bar counts) and exits 1 if there is one."""
        s = settings()
        if (missing := _store_missing(s)) is not None:
            raise missing
        try:
            official = pl.read_csv(reference, schema_overrides={"session": pl.Date}).select(
                "session", pl.col("close").cast(pl.Float64)
            )
            with open_read_only(s) as conn:
                stored = prices_as_of(conn, clock(), [f"BENCH:{symbol}"], traded_only=True)
            gaps = close_gaps(stored, official, s.index_check.max_close_gap)
        except (ValueError, OSError, pl.exceptions.PolarsError) as exc:
            raise _fail(_scrubbed(f"close-gap failed: {exc}", s), USAGE_ERROR) from None
        except StoreLockedError as exc:
            raise _fail(_scrubbed(f"store busy: {exc}", s), ExitCode.FAILED) from None
        typer.echo(
            f"close-gap {symbol}: {gaps.height} of {official.height} official sessions "
            f"off by more than {s.index_check.max_close_gap:.2%} (nothing written)"
        )
        for row in gaps.iter_rows(named=True):
            gap = "no stored bar" if row["gap"] is None else f"{row['gap']:+.2%}"
            typer.echo(
                f"{row['session']}  stored {row['stored']}  official {row['official']}  {gap}"
            )
        if gaps.height:
            raise typer.Exit(ExitCode.FAILED)

    picks_app = typer.Typer(no_args_is_help=True, help="The weekly pick-list paper book.")
    app.add_typer(picks_app, name="picks", rich_help_panel=_PANEL_BY_COMMAND["picks"])

    def picks_refusal(err: PicksRefused) -> typer.Exit:
        for line in err.lines:
            typer.echo(line, err=True)
        return typer.Exit(ExitCode.FAILED)

    @picks_app.command("run")
    def picks_run(
        file: Annotated[Path, typer.Option(help="the pick file")],
        dry_run: Annotated[
            bool, typer.Option("--dry-run/--no-dry-run", help="print orders, send none")
        ] = True,
        book: Annotated[
            str, typer.Option(help="pick book: slow (weekly) or fast (daily)")
        ] = "slow",
    ) -> None:
        """Validate a pick list and send (or with --dry-run only print) its orders."""
        try:
            picks_commands.run_picks(
                file,
                dry_run,
                settings=settings,
                clock=clock,
                broker=broker,
                out=typer.echo,
                book=book,
            )
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("manage")
    def picks_manage_cmd(
        book: Annotated[str, typer.Option(help="pick book: slow (weekly) or fast (daily)")],
        dry_run: Annotated[
            bool, typer.Option("--dry-run/--no-dry-run", help="print orders, send none")
        ] = True,
    ) -> None:
        """Exits only, no list: close held names past the profile's hold limit, past the
        pick's stated hold_days, or at its sell condition. Safe to schedule daily."""
        try:
            picks_manage.manage_book(
                dry_run, settings=settings, clock=clock, broker=broker, out=typer.echo, book=book
            )
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("stop")
    def picks_stop(
        reason: Annotated[str, typer.Option(help="why the book is stopped")],
        book: Annotated[str, typer.Option(help="pick book: slow (weekly) or fast (daily)")],
    ) -> None:
        """Engage the book's kill switch by hand; `picks run` then submits nothing."""
        try:
            picks_guard_cmd.stop_book(book, reason, settings=settings, clock=clock, out=typer.echo)
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("resume")
    def picks_resume(
        reason: Annotated[str, typer.Option(help="why it is safe to trade again")],
        book: Annotated[str, typer.Option(help="pick book: slow (weekly) or fast (daily)")],
    ) -> None:
        """Release the kill switch (the only way), recording the reason."""
        try:
            picks_guard_cmd.resume_book(
                book, reason, settings=settings, clock=clock, broker=broker, out=typer.echo
            )
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("reconcile")
    def picks_reconcile(
        book: Annotated[
            str, typer.Option(help="pick book: slow (weekly) or fast (daily)")
        ] = "slow",
    ) -> None:
        """Compare the book's orders with the broker; a break engages the switch."""
        try:
            picks_guard_cmd.reconcile_book(
                book, settings=settings, clock=clock, broker=broker, out=typer.echo
            )
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("status")
    def picks_status(
        book: Annotated[
            str, typer.Option(help="pick book: slow (weekly) or fast (daily)")
        ] = "slow",
    ) -> None:
        """Positions, cash, switch state and cause, last reconcile, last run."""
        try:
            picks_guard_cmd.status_book(
                book, settings=settings, clock=clock, broker=broker, out=typer.echo
            )
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("report")
    def picks_report(
        book: Annotated[
            str, typer.Option(help="pick book: slow (weekly) or fast (daily)")
        ] = "slow",
    ) -> None:
        """Score the stored lists from stored prices against SPY, QQQ and a random control."""
        try:
            picks_commands.report_picks(settings=settings, clock=clock, out=typer.echo, book=book)
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("score")
    def picks_score(
        book: Annotated[str, typer.Option(help="pick book: fast, slow or all")] = "all",
    ) -> None:
        """Score resolved probability forecasts against 0.50 and prior base rate."""
        try:
            picks_ledger.score_book(settings=settings, clock=clock, out=typer.echo, book=book)
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("shadow")
    def picks_shadow_command(
        book: Annotated[str, typer.Option(help="pick book id")],
        report: Annotated[bool, typer.Option("--report", help="paired daily differences")] = False,
    ) -> None:
        """Update the book's shadow records, optionally reporting every paired variant."""
        try:
            typer.echo(picks_shadow.run_book(settings(), book, clock(), report=report))
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("predict")
    def picks_predict(
        file: Annotated[
            Path | None, typer.Option(help="the pick file, with horizon and comparison")
        ] = None,
        book: Annotated[
            str, typer.Option(help="pick book: slow (weekly) or fast (daily)")
        ] = "slow",
        backfill: Annotated[
            bool,
            typer.Option(
                "--backfill",
                help="record the book's already stored lists (no file); stored rows are skipped",
            ),
        ] = False,
    ) -> None:
        """Validate a pick file as dated predictions and append them to the book's ledger."""
        try:
            if backfill == (file is not None):
                raise PicksRefused("refused: give exactly one of --file and --backfill")
            if backfill:
                picks_ledger.predict_stored(
                    settings=settings, clock=clock, out=typer.echo, book=book
                )
            else:
                assert file is not None
                picks_ledger.predict_file(
                    file, settings=settings, clock=clock, out=typer.echo, book=book
                )
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("correct")
    def picks_correct(
        file: Annotated[Path, typer.Option(help="a pick file with the one corrected row")],
        id: Annotated[str, typer.Option(help="the prediction id to supersede")],
        book: Annotated[
            str, typer.Option(help="pick book: slow (weekly) or fast (daily)")
        ] = "slow",
    ) -> None:
        """Append a corrected row that references the old one (both stay in the ledger)."""
        try:
            picks_ledger.correct_prediction(
                file, id, settings=settings, clock=clock, out=typer.echo, book=book
            )
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("resolve")
    def picks_resolve(
        book: Annotated[
            str, typer.Option(help="pick book: slow (weekly) or fast (daily)")
        ] = "slow",
    ) -> None:
        """Score every prediction whose horizon has ended and append its resolution."""
        try:
            picks_ledger.resolve_book(settings=settings, clock=clock, out=typer.echo, book=book)
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("ledger-report")
    def picks_ledger_report(
        book: Annotated[
            str, typer.Option(help="pick book: slow (weekly) or fast (daily)")
        ] = "slow",
    ) -> None:
        """Print the ledger's numbers by source and screen (no verdict)."""
        try:
            picks_ledger.report_book(settings=settings, clock=clock, out=typer.echo, book=book)
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @picks_app.command("summary")
    def picks_summary(
        book: Annotated[
            list[str] | None, typer.Option("--book", help="a book id; default every book")
        ] = None,
    ) -> None:
        """Print each book's headline line and numbers, as the Desk page shows them."""
        s = settings()
        views: list[picks_desk.BookView] = []
        pending: list[tuple[str, date]] = []
        if Path(s.store.path).exists():
            with open_read_only(s) as conn:
                views = picks_desk.build_desk(conn, s, clock(), book)
                base = PicksConfig()
                pending = picks_desk.pending_books(
                    conn, s, picks_commands.picks_dir(s, base), base.book_id,
                    [v.book_id for v in views], clock(), book,
                )  # fmt: skip
        for line in picks_desk.summary_lines(views, pending):
            typer.echo(line)

    @picks_app.command("pack")
    def picks_pack(
        as_of: Annotated[
            str | None, typer.Option(help="YYYY-MM-DD; default latest session")
        ] = None,
        out: Annotated[Path | None, typer.Option(help="CSV path; the .md goes beside it")] = None,
        ticker: Annotated[str | None, typer.Option(help="print one company's detail")] = None,
        book: Annotated[
            str, typer.Option(help="pick book: slow (weekly) or fast (daily)")
        ] = "slow",
    ) -> None:
        """Write the eligible universe's stored facts, or with --ticker one company's detail."""
        try:
            picks_pack_module.pack_picks(
                settings=settings,
                clock=clock,
                as_of=as_of,
                out=out,
                ticker=ticker,
                echo=typer.echo,
                book=book,
            )
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @discovery_app.command("screen")
    def discovery_screen(
        file: Annotated[Path, typer.Argument(help="a screen file (explore question + [screen])")],
        as_of: Annotated[
            str | None, typer.Option(help="YYYY-MM-DD; read-only preview, nothing is recorded")
        ] = None,
    ) -> None:
        """Evaluate a screen for the latest completed session and record its list (append-only);
        with --as-of, only print the list for that date."""
        try:
            day = date.fromisoformat(as_of) if as_of else None
        except ValueError:
            raise _fail("--as-of must be YYYY-MM-DD", USAGE_ERROR) from None
        try:
            _echo_scrubbed(
                discovery_commands.run_screen(settings(), clock, file, day, save=day is None),
                settings(),
            )
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @discovery_app.command("control-list")
    def discovery_control_list(
        screen_id: Annotated[str, typer.Argument(help="the screen's id")],
        on: Annotated[str | None, typer.Option("--date", help="default: its latest list")] = None,
        out: Annotated[Path | None, typer.Option(help="write the pick file here")] = None,
    ) -> None:
        """The control book's pick file: the top names of a screen's recorded list."""
        try:
            day = date.fromisoformat(on) if on else None
        except ValueError:
            raise _fail("--date must be YYYY-MM-DD", USAGE_ERROR) from None
        try:
            _echo_scrubbed(
                discovery_commands.control_list(settings(), screen_id, day, out), settings()
            )
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @discovery_app.command("attribution")
    def discovery_attribution_cmd(
        book: Annotated[
            str, typer.Option(help="pick book: slow (weekly) or fast (daily)")
        ] = "slow",
    ) -> None:
        """Split resolved predictions' returns into market, sector, screen and pick parts
        (read only; groups print at n >= 30)."""
        try:
            discovery_attribution.attribution_report(
                settings=settings, clock=clock, out=typer.echo, book=book
            )
        except PicksRefused as err:
            raise picks_refusal(err) from None

    @discovery_app.command("weekly-note")
    def discovery_weekly_note_cmd() -> None:
        """Write the week's plain-English note (code-computed, no LLM) under the discovery
        folder: ledger, findings, attribution, nightly status and the books' scoreboard."""
        s = settings()
        try:
            discovery_note.weekly_note(settings=settings, clock=clock, out=typer.echo)
        except (PicksRefused, ValueError, OSError) as exc:
            raise _fail(_scrubbed(f"weekly-note: {exc}", s), ExitCode.FAILED) from None

    return app


#: The umask `main` sets (#3652): owner-only. A fixed security default, not a tunable,
#: so it is not a config value: the store, its backups, the raw archive and the
#: research records hold positions, orders and broker account data.
_PRIVATE_UMASK = 0o077


def main() -> None:
    """Console-script entry point (`[project.scripts] tradepartner`).

    Sets the process umask to `_PRIVATE_UMASK` first (#3652): every file and
    directory this process creates is owner-only (`0600`, `0700`). Files and
    directories that already exist keep their mode; nothing is re-moded. Child
    processes (the dashboard and its children, the scheduled jobs' children)
    inherit the umask. Only here: `make_app` and the import leave it alone.

    An exception no command caught prints one failure line and its scrubbed traceback
    to stderr and exits 1 (#3697). Click turns its own usage errors, aborts and a
    command's `typer.Exit` into `SystemExit` before they reach here, so their output
    and exit codes are untouched."""
    os.umask(_PRIVATE_UMASK)
    try:
        make_app()()
    except (typer.Exit, typer.Abort):
        raise
    except Exception as exc:
        _echo_escaped(exc)
        sys.exit(ExitCode.FAILED)


if __name__ == "__main__":
    main()
