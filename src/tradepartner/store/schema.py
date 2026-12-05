"""DuckDB DDL for the point-in-time store (spec "Data / interfaces" > Tables).

Every **fact table** carries the four common columns from ADR 0003 rule 1
and the spec's "Definitions": `known_at`, `ingested_at`, `source`,
`provenance`, plus two `CHECK` constraints (`known_at <= ingested_at`, and
`provenance` restricted to a set of allowed values). That allowed set is
**per table**, not the same five values everywhere: `prices_daily` only
ever gets `bar` rows; `corporate_actions` only `action`; `facts` and
`delistings` only `filing` (spec "Data / interfaces" > Master column
sources: shares outstanding and delistings both name a filing as the only
source); `securities`, `listings` and `classifications` allow `filing`,
`snapshot` and `snapshot_static` (the master table sources different
columns of these three from filings vs. snapshots), and `listings` and
`classifications` also allow `filing_name` (version 26, #1597: a ticker
read from a filing's own file names rather than a tagged fact).
`ingestion_runs` is
not a fact table — it records ingest job status, not a point-in-time fact
— so it has none of the four common columns and no provenance concept.

DuckDB accepts a naive (tz-unaware) `datetime` as a `TIMESTAMPTZ`
parameter without raising, interpreting it in the connection's configured
session `TimeZone` (UTC here only because `tradepartner.store.db
.configure_connection` pins it) rather than rejecting it — so the
`CHECK`/`NOT NULL` constraints here cannot themselves enforce
tz-awareness. `tradepartner.store.db.insert_row` validates that in Python,
by column type, before any row reaches these tables.

`init_schema(conn)` is idempotent: every statement is `CREATE ... IF NOT
EXISTS`, and each `schema_version` bookkeeping row is inserted only once.
If a store records a version this code has no path from (anything other
than 2 to 11 or `CURRENT_SCHEMA_VERSION`), `init_schema` raises
`SchemaVersionError` rather than silently operating against a shape it
does not know about.

Schema versions (the Phase 3 spec req 9 says "version 2" for the
registry; #83 took version 2 first, so the registry is version 3):

- **Version 1**: the Phase 2 fact tables, `ingestion_runs` and
  `schema_version` (`TABLE_NAMES`). No migration: a version-1 store raises
  `SchemaVersionError` and is rebuilt (#83).
- **Version 2** (#83): adds `corporate_actions.announced_at`.
- **Version 3** (#117): adds the eight trial-registry tables
  (`REGISTRY_TABLE_NAMES`). The migration from version 2 is additive: it
  creates the registry tables and appends a version-3 row to
  `schema_version`; no fact table, `ingestion_runs` row or existing
  `schema_version` row changes. It runs on any writable connection that
  calls `init_schema`. A read-only connection never migrates: on a
  version-2 (or empty) store it raises `RegistryNotInitialised`, which the
  read-only dashboard pages turn into a "registry not initialised" state.
- **Version 4** (#108): `corporate_actions` gains `source_action_id` and
  `cancelled` and the unique index `corporate_actions_identity`. DuckDB
  cannot add a NOT NULL column or change a UNIQUE constraint in place, so
  the migration from version 2 or 3 rebuilds the table: a new table with
  the version-4 DDL, every existing row copied with `source_action_id =
  ''` and `cancelled = FALSE` (an id-less, live row: its identity is still
  `(security_id, action_type, ex_date)`, so as-of reads see exactly what
  they saw before), the old table dropped and the new one renamed. A
  version-2 store gets the registry tables too, and both version rows.
  Every other table is untouched. The whole of `init_schema` runs in one
  transaction (the caller's, if one is open, as in `open_for_write`), so a
  failed migration leaves the store as it was. A read-only connection
  never migrates: a version-3 store raises `SchemaVersionError` naming the
  fix (open it for writing once).
- **Version 5** (Phase 4 T49): adds the paper-trading journal tables
  (`JOURNAL_TABLE_NAMES`). The migration from version 2, 3 or 4 is
  additive for the journal: it creates the journal tables and appends a
  version-5 row (after the version-3 and version-4 steps when those are
  due); no fact or registry table changes. **Any** write connection
  migrates, `ingest` included, so the owner's store reaches version 5 on
  the first nightly run after this version is pulled: the owner copies the
  store file before that pull (the Phase 4 runbook repeats this). A
  read-only connection never migrates, and it accepts a version-4 store as
  a pre-journal version, so fact and registry reads keep working there; a
  journal read on such a store is `store.journal`'s
  `JournalNotInitialised`, raised when the tables are absent.
- **Version 6** (#332): `order_events.reason` becomes a nullable closed set
  (`ORDER_EVENT_REASONS`), so a misspelt `halt` or `not_received` can no
  longer turn off `plan.decision_state`'s protection of a halted or
  never-received buy. DuckDB cannot add a `CHECK` in place, so the
  migration from version 5 rebuilds `order_events` with the version-6 DDL,
  every row kept; it first refuses with `SchemaVersionError`, changing
  nothing, if a stored reason is outside the set. A store at version 4 or
  earlier gets the version-6 journal directly and both version rows. A
  read-only connection accepts a version-5 store (reads do not depend on
  the `CHECK`).
- **Version 7** (#377): `decisions.reason` becomes a nullable closed set
  (`DECISION_REASONS`), so a misspelt `left_targets` or `window_stop` can
  no longer turn a full exit into a trim or hide a forced exit's residue
  from `plan`. The migration from version 6 rebuilds `decisions` as
  version 6 rebuilt `order_events`, every row kept in insertion order; it
  first refuses with `SchemaVersionError`, changing nothing, if a stored
  reason is outside the set. A version-5 store gets both rebuilds and both
  version rows, in the one transaction. A read-only connection accepts a
  version-5 or version-6 store (reads do not depend on either `CHECK`).
- **Version 8** (#472): `resume_invocations` gains `accept_rejections`
  (`paper resume --accept-rejections`, the owner's flag), and the new
  `resume_acceptances` table records, for a resume given the flag, the
  rejection-cap verdicts it accepted (`accepted_json`, `[]` for none).
  DuckDB cannot add a NOT NULL column in place, so the migration from
  version 5, 6 or 7 rebuilds `resume_invocations` with the version-8 DDL,
  every row kept in insertion order with `accept_rejections = FALSE` (no
  earlier resume could be given the flag), and the DDL pass creates
  `resume_acceptances`. A store at version 4 or earlier gets the version-8
  journal directly. A read-only connection accepts a version-7 store, so
  every other read keeps working (`store.journal.require_journal` does not
  ask for `LATER_JOURNAL_TABLE_NAMES`); a `resume_invocations` or
  `resume_acceptances` read there fails on the missing column or table
  (only `paper resume`'s write path reads them).
- **Version 9** (#571, spec req 17, plan T84): the owner settlement of an
  order the journal cannot close. `owner_settled_unknown` joins
  `ORDER_EVENT_REASONS` and `settle_order` joins `overrides.kind`;
  `overrides` gains a nullable `client_order_id`, set exactly for a
  `settle_order` row (`CHECK ((kind = 'settle_order') = (client_order_id IS
  NOT NULL))`). Additive: both `CHECK` sets only grow, so no stored row can
  fall outside them. DuckDB cannot change a `CHECK` or add a column with a
  table `CHECK` in place, so the migration from version 5, 6, 7 or 8 rebuilds
  `order_events` and `overrides` as version 6 rebuilt `order_events`, every
  row kept in insertion order, each `overrides` row given `client_order_id =
  NULL` (no earlier row could be a `settle_order`). A store at version 4 or
  earlier gets the version-9 journal directly. A read-only connection accepts
  a version-8 store, so every other read keeps working. Only a command that
  calls `init_schema` on its write connection migrates (`ingest`, `backfill`,
  `paper start`, a backtest run, `hypothesis register`, `decision gap-signoff`); `store.db
  .open_for_write` alone does not. Until one has run, every `overrides` read
  (`store.journal.overrides_for`: `paper check`, `paper run`'s planning and
  kill-switch read, `paper stop`, `paper override`, the override
  page) and write fails loudly on the missing column, never silently: the
  nightly ingest, which `paper run`'s freshness check requires anyway,
  migrates the store, and after pulling this version the owner runs one
  ingest (copying the store file first, as for version 5) before any `paper`
  command.
- **Version 10** (#660, T76; renumbered from 9 at ready time — T84/#714
  landed version 9 first, per the plan line's stated rule that whichever
  of the two PRs lands second renumbers): adds `statement_facts` (as-filed
  revenue, cost of revenue, gross profit, total assets and operating cash
  flow; the 2026-10-03 amendment, "Amendment 2026-10-03 (#660)" in the
  spec). Purely additive, like version 3 and version 5: the migration
  from version 5, 6, 7, 8 or 9 just creates the table and appends a
  version-10 row; no existing table changes. A store at version 4 or
  earlier gets it directly alongside the journal tables. Unlike every
  other fact table here, its UNIQUE key (`cik, fact_name, period_end,
  period_days`) excludes `known_at`: the table is the one deliberate
  exception to the "Definitions" revision rule — it holds the
  first-accepted vintage of each key for ever, and a later filing
  carrying the same key (an identical comparative or a differing
  restatement) is never stored, so there is no revision to key on. A
  read-only connection accepts a version-9 store without migrating it; a
  direct `statement_facts` read there fails on the missing table, as does
  anything that loops over every `TABLE_NAMES` table expecting them all
  to exist (`health.py`, `registry.store_max_ingested_at`) — loudly, and
  the next writable `init_schema` call migrates the store.
- **Version 11** (#859): retraction in the append-only master.
  `securities` and `listings` gain `retracted BOOLEAN NOT NULL DEFAULT
  FALSE`: a row with it set is a revision of its key, stamped at the
  correcting run, that withdraws the key from its own `known_at` on, as
  `corporate_actions.cancelled` withdraws an action (#108); an as-of read
  before it still sees the old row. Also the non-fact `master_underived`
  table (each master check's stored rows the current rules no longer
  derive; `health`'s `underived_master_rows`). `_TABLE_DDL` stays pinned
  at its version-4 shape, so after the DDL pass `init_schema` rebuilds the
  two tables with the version-11 DDL (`_migrate_retracted`) on every
  store without the column, a fresh one included, every row kept in
  insertion order with `retracted = FALSE`. A read-only connection accepts
  a version-10 (or older) store: it has no retraction, so the master reads
  (`has_retracted`) take every row as live, as before; `paper start` reads
  the master before its write connection migrates.
- **Version 12** (#926, research-registry plan T80; spec req 1): the five
  research-registry tables (`RESEARCH_TABLE_NAMES`: registrations, dataset
  versions, runs, results, decisions) and `trial_results.n_research
  INTEGER` (nullable, req 9). Purely additive, like version 3 and version
  10: the migration from version 11 (or any earlier migratable version,
  after its own steps) creates the tables, adds the column by `ALTER TABLE`
  so the pinned `_REGISTRY_TABLE_DDL` never changes (NULL on every existing
  row; a fresh store gets the column the same way), and appends a
  version-12 row; no fact, journal or other registry table changes. The
  research tables are neither fact nor registry nor journal tables (see
  below) and stay out of `TABLE_NAMES`, so the look-ahead harness never
  sees them. Any writing `init_schema` migrates, so the owner's store takes
  version 12 at its first writing job after this version is pulled (the
  research-registry plan, "Schema version"). A read-only connection accepts
  a version-11 store without migrating it: every non-research read keeps
  working, a research read raises `ResearchNotInitialised`
  (`require_research`, which the research readers call first) and a
  `trial_results.n_research` read fails on the missing column.
- **Version 13** (#720, #1033, T85d; profitability amendment #1033 B3): the
  six `PROFITABILITY_REBALANCE_COLUMNS` on `trial_rebalances` — `n_ranked`,
  `n_excluded_no_facts`, `n_excluded_stale_facts`, `n_excluded_sector`,
  `n_excluded_malformed` and `n_derived` (each nullable `INTEGER`), the
  `profitability` family's per-rebalance ranking and exclusion counts.
  Purely additive, like version 12: the migration from version 12 (or any
  earlier migratable version, after its own steps) adds the six columns by
  `ALTER TABLE` so the pinned `_REGISTRY_TABLE_DDL` never changes (NULL on
  every existing row; a fresh store gets the columns the same way), and
  appends a version-13 row; no fact, journal, research or other registry
  table changes. `store.registry.write_rebalances` can write the six counts
  for a `profitability` trial's rows and leaves them NULL for a `momentum`
  one (`store.registry.RebalanceRow`'s six new fields are optional,
  defaulting to `None`; the engine itself does not fill them yet — T85e).
  Any writing `init_schema` migrates, so the owner's
  store takes version 13 at its first writing job after this version is
  pulled. A read-only connection accepts a version-12 store without
  migrating it: every other read keeps working; a read of the six columns
  there fails on the missing columns, same as `n_research` on a
  version-11 store.
- **Version 14** (#1074, #1153, strategy-interface plan T127; ADR 0014
  point 3): generic rebalance counts and exclusion reasons. The
  `trial_rebalance_counts(trial_id, session, name, value)` table
  (`REBALANCE_COUNTS_TABLE_NAME`, `UNIQUE (trial_id, session, name)`), one
  row per count a rebalance's plan reports, written once per rebalance at
  the trial's base cost level, as `trial_weights` is; `trial_rebalances
  .n_excluded_no_history` becomes nullable (NULL for a family that does not
  report it, as the six `PROFITABILITY_REBALANCE_COLUMNS` are for
  `momentum`); and `signals.reason` leaves `JOURNAL_ENUMS` for its own
  `CHECK`, `selected`, `below_cut` or any `excluded_<reason>`
  (`SIGNAL_REASONS`, `EXCLUDED_REASON_PREFIX`). The migration from version
  13 (or any earlier migratable version, after its steps) is additive: it
  rebuilds `signals` with the wider `CHECK` and every row kept in insertion
  order (a journal store, versions 5 to 13; DuckDB cannot alter a `CHECK`
  in place, as for `order_events` at version 6), creates the counts table
  and fills it from each `(trial_id, session)`'s lowest-cost
  `trial_rebalances` row, one row per `REBALANCE_COUNT_COLUMNS` column that
  is not NULL, drops the NOT NULL by `ALTER TABLE` (so the pinned
  `_REGISTRY_TABLE_DDL` never changes; a fresh store loses it the same
  way), and appends a version-14 row, all in `init_schema`'s one
  transaction, so a failed step leaves the store at its previous version.
  The fixed count columns are still written, from the same counts by name
  (`store.registry.write_rebalances`), until a later issue retires them. A
  read-only connection accepts a version-13 store without migrating it:
  every read but `trial_rebalance_counts` works.
- **Version 15** (#1179, strategy-lab plan T97, version "P"; strategy-lab
  spec reqs 8 and 9, Definitions "Vintage" and "Detail level"): the
  period keys. `trials` gains `detail_level VARCHAR` (`full` on every
  existing row), `data_vintage TIMESTAMPTZ` and `code_tree_sha256 VARCHAR`
  (NULL on every existing row), and `trial_results` gains `sharpe_unit
  VARCHAR` (NULL on every existing row, read as `monthly`; `annual` on
  every row written from now on), all by `ALTER TABLE` after the DDL pass,
  so the pinned `_REGISTRY_TABLE_DDL` never changes and a fresh store gets
  them the same way. The migration from version 14 (or any earlier
  migratable version, after its steps) also inserts into `trial_metrics`,
  for every existing trial's rows, each `*_monthly` row copied under its
  `*_period` name, `n_periods` from `n_months`, `periods_per_year = 12`,
  `turnover_annual = 12 * turnover_monthly` and `sharpe_annual_excess_spy =
  sqrt(12) * sharpe_monthly_excess_spy` (NULL stays NULL, as for SPY): every
  pre-version-15 trial is `month_end`. The `*_monthly` and `n_months` rows
  stay (append-only) and nothing reads them afterwards. No other table
  changes. A read-only connection accepts a version-14 store without
  migrating it: every read but the four columns and the period rows works.
- **Version 16** (#1195, strategy-lab plan T113, version "L"; strategy-lab
  spec "Data / interfaces" > Tables, Definitions "Frozen-key defaults" and
  "Family rules"): the lab migration. A store migrating from version 15 (or
  any earlier migratable version, after its steps) gets
  `lab_schema.apply_lab_schema` (the eight `LAB_TABLE_NAMES` tables, and
  `trial_results.status` and `owner_decisions.kind` rebuilt with the lab's
  values, every row kept byte-identical), then, from the `hypotheses` rows
  that exist at that moment: one `pre_lab_hypotheses` row for **every** one
  (whatever keys its `params` hold), one `hypothesis_fingerprints` row for
  every one (`frozen.fingerprint` over `frozen.frozen_values`; duplicates
  kept, `lab_registry.fingerprint_registered` returns the earliest), and one
  `family_rules` row per family from its earliest (lowest id) hypothesis:
  its window, every frozen value under `FORBIDDEN_AXIS_PREFIXES`, the live
  caps, `min_sharpe_variance_annual` and `axis_lattice` from `Settings`,
  `FAMILY_PARENTS`' parent and a NULL `sr_star_seed_annual`. No hypothesis
  is registered and no other table changes. A **fresh** store is created at
  version 16 **without** the lab tables (strategy-lab plan choice 2: a
  store without them keeps the Phase 3 rules; the `lab_store` test fixture
  applies them), so `is_lab_initialised` stays the test, never the version.
  `REGISTRY_TABLE_NAMES` lists the lab tables after the eight Phase 3 ones.
  A read-only connection accepts a version-15 store without migrating it:
  every read but the lab tables works (`lab_schema.require_lab` raises
  `LabNotInitialised`).
- **Version 17** (#1258, ADR 0015 seams 1 to 3, plan T132): the expansion
  seams. `book_id VARCHAR NOT NULL DEFAULT 'main'` (`DEFAULT_BOOK_ID`, the
  one book every row written before T133 belongs to) on `paper_windows`,
  `decisions`, `orders`, `positions_daily`, `lots`, `disposals`,
  `adjustments` and `reconciliations`; `position_side VARCHAR NOT NULL
  DEFAULT 'long'` (`POSITION_SIDES`, a `CHECK` like every other closed set)
  on `decisions`, `orders`, `positions_daily`, `lots` and `disposals`; and,
  on `orders`, the read-side shape seam 3 reserves (`order_type`,
  `time_in_force`, `limit_price`, `stop_price`, `asset_class`, `order_class`,
  `multiplier`, `parent_order_id`; the five defaults in `ORDER_SHAPE_DEFAULTS`
  the DDL is generated from, and no `CHECK` on them: T135b's refusal is the
  guard). DuckDB cannot add a NOT NULL column in place, so the migration
  `_migrate_expansion_seams`, run by `init_schema` after `_migrate_lab`,
  rebuilds each of the eight tables that lacks `book_id` with the version-17
  DDL, every row kept in insertion order with the new columns at their
  defaults; a table another migration already rebuilt from the current
  `_CREATE_*` DDL (a version-6 `decisions`) is left alone, as
  `_migrate_retracted` tests. A read-only connection accepts a version-16
  store for fact, registry and lab reads, but a journal read raises
  `SchemaVersionError` (`store.journal.require_journal`, naming the fix:
  open it for writing once): `journal._select` selects every row-type field,
  so every read of the eight tables, the ops page and `open_window` included,
  would otherwise fail with a binder error.
- **Version 18** (#1319, data-foundation plan T140b; ADR 0016 point 6): named
  data releases and the development boundary. `owner_decisions.kind` gains
  `data_release` and `development_boundary` (`lab_schema.RELEASE_DECISION_KINDS`,
  also the tail of `LAB_DECISION_KINDS`), the `CHECK` rebuilt by
  `lab_schema.widen_enum` as the lab migration rebuilt it (every row kept in
  insertion order, byte-identical, every kind kept), and `trials` gains a
  nullable `development_boundary DATE` by `ALTER TABLE` (NULL on every existing
  row). `_migrate_release_kinds` runs on every fresh or migrating writable
  store (a fresh one too, since `_REGISTRY_TABLE_DDL` keeps its version-4
  pin), never on one already at 18; it is idempotent. No fact, journal,
  research or lab table changes, and nothing writes the `development_boundary`
  kind or column until T142b. A read-only connection accepts a version-17
  store: every read works but the new column, which nothing reads before
  T142b.
- **Version 19** (#1370, paper-trading plan T154; ADR 0017 B.6): `alerts`
  gains `book_id VARCHAR NOT NULL DEFAULT 'main'` (`DEFAULT_BOOK_ID`), so the
  session-scoped kinds (`no_window`, `locked`) dedupe per (book, kind,
  session) and a page can filter by book. Additive: DuckDB cannot add a NOT
  NULL column in place, so `_migrate_alert_books`, run by `init_schema` after
  `_migrate_release_kinds` on a migrating writable store, rebuilds `alerts`
  with the version-19 DDL where it lacks `book_id`, every row kept in
  insertion order with `book_id = 'main'` (every alert before version 19 is
  book `main`'s, the one book there was) and every other column unchanged.
  No other table changes; `paper_windows` and the seven other expanded tables
  already carry `book_id` (version 17). A read-only connection accepts a
  version-18 store: every read works but `store.journal.alerts_for`, which
  only the writing `execution.alerts.Alerter` calls, and a writer migrates
  first. T157 takes version 20, chained after this.
- **Version 20** (#1388, paper-trading plan T157; ADR 0017 part E): the two
  shakedown decision kinds. `owner_decisions.kind` gains `shakedown_span` and
  `shakedown_note` (`lab_schema.SHAKEDOWN_DECISION_KINDS`, also the tail of
  `LAB_DECISION_KINDS`), the `CHECK` rebuilt by `lab_schema.widen_enum` as
  version 18 rebuilt it (every row kept in insertion order, byte-identical,
  every kind kept). `_migrate_shakedown_kinds` runs on every fresh or
  migrating writable store, never on one already at 20; it is idempotent. No
  other table changes: no journal row (H1's open window on book `main`
  included) is touched. A read-only connection accepts a version-19 store:
  every read works (a shakedown row cannot exist there, so
  `registry.shakedown_span` reads None).
- **Version 21** (#1358, data-foundation plan T164b; the spec's "Amendment
  2026-10-09 (#1358)"): adds `filing_events` (one row per 8-K or 8-K/A of an
  issuer CIK, the submissions payload's `items` string verbatim, `known_at =
  accepted_at`). Purely additive, like version 10: the migration from any
  earlier migratable version just creates the table (`init_schema`'s DDL
  pass, `_FILING_EVENTS_TABLE_DDL`) and appends a version-21 row; no existing
  table or row changes. Keyed by `cik`, as `statement_facts` is, with UNIQUE
  `(cik, accession)` excluding `known_at`: an accession is never reused, so
  the table has no revisions by construction. It joins `TABLE_NAMES` and
  `TABLE_PROVENANCE_VALUES` (`filing` only), so the look-ahead harness
  truncates it and `health`'s common-column rules cover it. Nothing writes it
  before T164e, behind `edgar.filing_events_enabled` (default off), and no
  trial reads it until #1382 is closed. A read-only connection accepts a
  version-20 store: every read works but a `filing_events` read, which fails
  on the missing table (the per-table loops in `health` and
  `registry.data_vintage` skip an absent table), and the next writable
  `init_schema` call migrates the store.
- **Version 22** (#1442, paper-trading plan T160b; strategy-lab spec req 1,
  amendment 2026-10-10; ADR 0017 part A): the `operations_book` decision kind.
  `owner_decisions.kind` gains `operations_book`
  (`lab_schema.OPERATIONS_DECISION_KINDS`, the new tail of
  `LAB_DECISION_KINDS`), the `CHECK` rebuilt by `lab_schema.widen_enum` as
  version 20 rebuilt it (every row kept in insertion order, byte-identical,
  every kind kept). `_migrate_operations_kinds` runs on every fresh or
  migrating writable store, never on one already at 22; it is idempotent. No
  other table changes: no journal row (H1's open window on book `main`
  included) is touched. A read-only connection accepts a version-21 store:
  every read works (an `operations_book` row cannot exist there, so
  `lab_registry.operations_book_for` reads None).
- **Version 23** (#1498, data-foundation plan T169; the spec's "Amendment
  2026-10-11 (#1498)", ADR 0020): adds `rates` (one row per series,
  observation date and value of a published interest-rate series, `DTB3`
  first; `known_at` = the close of the first XNYS session strictly after
  `vintage_date`, `adapters.rates.rate_known_at`, applied by the ingest).
  Purely additive, like version 21: the migration from any earlier
  migratable version just creates the table (`init_schema`'s DDL pass,
  `_RATES_TABLE_DDL`) and appends a version-23 row; no existing table or row
  changes. UNIQUE `(series, observation_date, known_at)`: a later vintage
  with a different value is a revision row with its own stamp. The table
  joins `TABLE_NAMES` and `TABLE_PROVENANCE_VALUES` (`release` only, a new
  `PROVENANCE_VALUES` member), so the look-ahead harness truncates it and
  `health`'s common-column rules cover it; T169b takes it out of
  `registry.data_vintage`. Nothing writes it before T169d. A read-only
  connection accepts a version-22 store: every read works but a `rates`
  read, which fails on the missing table (the per-table loops skip an
  absent table), and the next writable `init_schema` call migrates the
  store.
- **Version 24** (#1506, data-foundation plan T171; the spec's "Amendment
  2026-10-11 (#1506)", ADR 0021): adds `borrow_status` (one row per Alpaca
  `us_equity` asset per *change* of its tradability and borrow flags, from
  one unfiltered `GET /v2/assets` a day; `known_at` = the fetch time).
  Purely additive, like versions 21 and 23: the migration from any earlier
  migratable version just creates the table (`init_schema`'s DDL pass,
  `_BORROW_STATUS_TABLE_DDL`) and appends a version-24 row; no existing
  table or row changes. UNIQUE `(asset_id, known_at)`: `asset_id` is
  Alpaca's asset UUID, and a symbol may belong to more than one asset, so
  the id is the key. `present` is TRUE on every row written from a payload
  and FALSE on the one row written when an asset the store has is missing
  from a snapshot (its other columns carried from its last row);
  `borrow_status` is the payload's string verbatim, `''` when the field is
  absent, never NULL. The table joins `TABLE_NAMES` and
  `TABLE_PROVENANCE_VALUES` (`snapshot` only), so the look-ahead harness
  truncates it and `health`'s common-column rules cover it; T171b takes it
  out of `registry.data_vintage`. Nothing writes it before T171c. A
  read-only connection accepts a version-23 store: every read works but a
  `borrow_status` read, which fails on the missing table (the per-table
  loops skip an absent table), and the next writable `init_schema` call
  migrates the store.
- **25. 2026-10-12 (#1583)**, paper-trading amendment, item 2 of 5 (plan
  T183). The ledger books Alpaca `FEE` cash activities as `fee_cash`
  adjustments. `adjustments.kind` gains `fee_cash`; `adjustments` gains
  `broker_activity_id VARCHAR UNIQUE` (nullable, like `fills.broker_fill_id`,
  so a broker fee fact is booked once by its id); `paper_windows` gains
  `activities_seen_json VARCHAR` (nullable, the seen-set `paper start`
  records from the broker's activity list; null for every window started
  before T183, and never part of `frozen_json` or its hash). The `kind`
  `CHECK` is rebuilt exactly as version 20 rebuilt `owner_decisions`
  (`_migrate_fee_activities`: a staging rebuild of `adjustments` from its
  own DDL, every row kept, the column added, the `CHECK` widened; plus an
  additive `ALTER` for `activities_seen_json`), on every store, and it
  appends a version-25 row. A read-only connection accepts a version-24
  store: every read works but a reading of the two version-25 columns.
- **26** (#1597, data-foundation plan T184d; the spec's "Amendment
  2026-10-12 (#1597)"): `listings` and `classifications` allow
  `provenance = 'filing_name'`, a ticker read from a filing's own file names
  (a 10-K's XBRL instance file-name prefix, a Nasdaq Form 25's exhibit file
  name) rather than from a tagged fact, `known_at` = that filing's
  acceptance; classification rule 7 then writes the listing row's own
  provenance on its `suffix_*` row, never `snapshot_static` for a
  `filing_name` one (`store.classify`). The value is a `CHECK` constraint of
  the two tables and DuckDB cannot widen a `CHECK` in place, so the
  migration rebuilds both tables with the wider set (`_migrate_filing_name`,
  from `_FILING_NAME_TABLE_DDL`), every row kept in insertion order and
  byte-identical: the `CHECK` only widens, so no stored row can be refused
  and every as-of read returns what it did before. `_TABLE_DDL` keeps its
  version-4 pin (its hash in `test_journal_schema.py`), so a fresh store's
  two tables come from the DDL pass with the version-4 set and are rebuilt
  empty, exactly as version 11 rebuilt them with `retracted`
  (`_RETRACTION_TABLE_DDL`). A read-only connection accepts a version-25
  store: no read depends on the `CHECK`, and the next writable
  `init_schema` call migrates the store. Nothing writes a `filing_name` row
  before T184e, behind `edgar.filename_listings` (default off).
- **27. 2026-10-13 (#1627)**, paper-trading fix: the ledger books a stock
  dividend's fractional-share cash in lieu. `adjustments.kind` gains
  `cash_in_lieu`, a cash-only row (with the removed fractional `quantity`)
  keyed by the broker `CIL` activity id in the existing
  `broker_activity_id` column (`UNIQUE`, nullable), booked by reconciliation
  when the broker's `CIL` net_amount matches the expected cash (fractional
   remainder x the reference price) within a new `risk.cash_in_lieu_tolerance`
  (relative), exactly as `fee_cash` is booked by id. The `kind` `CHECK` is
  widened by the same staging rebuild of `adjustments` from its own DDL that
  version 25 and version 26 used (`_migrate_cash_in_lieu_kind`), every row
  kept and byte-identical (the `CHECK` only widens, so no stored row is
  refused and none can be a `cash_in_lieu` yet), and a version-27 row is
  appended. A read-only connection accepts a version-26 store: every read
  works, and the next writable `init_schema` call migrates it.
- **Version 28** (#1506, data-foundation plan T172b; the spec's "Amendment
  2026-10-11 (#1506)", spin-offs and name changes): adds `symbol_changes`
  (one row per Alpaca name change, `known_at` = the close of the first
  session strictly after its `process_date`). Purely additive, like versions
  21, 23 and 24: the migration from any earlier migratable version just
  creates the table and its identity index (`init_schema`'s DDL pass,
  `_SYMBOL_CHANGES_TABLE_DDL`) and appends a version-28 row; no existing
  table or row changes. The identity mirrors `corporate_actions_identity`:
  `(security_id, source_action_id)` when the id is non-empty, else
  `(security_id, old_symbol, new_symbol, process_date)`, each with
  `known_at`. The table joins `TABLE_NAMES` and `TABLE_PROVENANCE_VALUES`
  (`action` only); `registry.data_vintage` already leaves it out (T171b). A
  read-only connection accepts a version-27 store: every read works but a
  `symbol_changes` read, which fails on the missing table, and the next
  writable `init_schema` call migrates the store.
- **Version 29** (#1813, plan T202a; the spec's 2026-10-18 amendment item 2):
  `decision_events.reason` gains `skip_asset_unknown` and `skip_not_fractionable`
  (`DECISION_EVENT_REASONS`), and `order_events.reason` gains those two and
  `skip_untradable` (`ORDER_EVENT_REASONS`), each new value last. Both `CHECK`
  sets only grow, so no stored row falls outside them; DuckDB cannot change a
  `CHECK` in place, so the migration from any earlier migratable version
  rebuilds `decision_events` and `order_events` through a staging table as
  versions 6 and 7 rebuilt theirs, every row kept in insertion order, and
  refuses first (`SchemaVersionError`, no change) if a stored reason is
  outside the new set. The version-6 stray-value guard reads
  `ORDER_EVENT_REASONS`. A read-only connection accepts a version-28 store:
  every read works, and the next writable `init_schema` call migrates it.
- **Version 30** (#1713, T189c): additive `openfigi_types` current observations,
  one row per security per change, stamped after the mapping response. A
  `mapped = FALSE` row (FIGI fields `''`) records that a name no longer (or
  never) maps, so an absence is a stored fact, not a stale type. Trial
  vintage excludes the table. A read-only version-29 store serves older reads.
- **Version 31** (#821, data-foundation plan T187; the spec's 2026-10-12
  amendment, "The row"): the `successor_chains` table, created by the DDL
  pass (`_SUCCESSOR_CHAINS_TABLE_DDL`) and a version-31 row appended; no
  existing table changes. A read-only connection accepts a version-30 store:
  every read works but a `successor_chains` read, which fails on the missing
  table, and the next writable `init_schema` call migrates the store.
- **Version 32** (plan T202b; the spec's 2026-10-18 amendment items 4 and 11,
  ADR 0023 D2): `order_events.status` gains `pending_unresolved`, appended last,
  the non-terminal, unacknowledged status an acknowledgement timeout leaves on
  the run's one unresolved order. The `CHECK` set only grows, so no stored row
  falls outside it; DuckDB cannot change a `CHECK` in place, so the migration
  from versions 29 to 31 rebuilds `order_events` through a staging table
  (`_migrate_pending_unresolved`), every row kept in insertion order (an older
  store gets the widened set from the rebuilds of its own earlier steps). A
  read-only connection accepts a version-31 store: no read depends on the
  status `CHECK`, and the next writable `init_schema` call migrates it.
- **Version 33** (#1792, plan T210b; the spec's 2026-10-18 amendment item 2):
  `trial_metrics` gains `cost_level_kind VARCHAR NOT NULL` with a `CHECK`
  `IN ('base', 'ladder', 'measured')`, the companion of `cost_per_side_bps`
  that labels the measured cost level the kill ladder's rung 1 reads. DuckDB
  cannot add a NOT NULL column with a table `CHECK` in place, so the migration
  `_migrate_cost_level_kind` rebuilds `trial_metrics` from its own DDL
  (`_COST_LEVEL_KIND_TABLE_DDL`), every row kept in insertion order and
  backfilled: `base` where the row's `cost_per_side_bps` equals its trial's
  stored `costs.per_side_bps` (its hypothesis's `params_json`, a lab-baseline
  key in every stored set) and `ladder` elsewhere, so no value moves. The
  `UNIQUE (trial_id, series, cost_per_side_bps, metric)` is unchanged. A
  read-only connection accepts a version-32 store: no read depends on the
  column (the backtest page falls back to `base`/`ladder` by its level).
- **Version 34** (plan T228; the spec's 2026-10-19 amendment items 5 and 12,
  #1872, #1877): `decisions.reason` gains `skip_not_borrowable`,
  `skip_short_price`, `cover_delisted`, `cover_drift` and `cover_not_borrowable`
  (`DECISION_REASONS`); `decision_events.reason` and `order_events.reason` gain
  `skip_not_borrowable` and `skip_short_price`; `decisions.decision` gains
  `skip_not_borrowable` and `skip_short_price` as decision kinds, each value
  last. The `CHECK` sets only grow, so no stored row falls outside them; DuckDB
  cannot change a `CHECK` in place, so the migration from any earlier migratable
  version rebuilds `decisions`, `decision_events` and `order_events` through
  staging tables (`_migrate_short_reasons`), every row kept in insertion order.
  It first refuses with `SchemaVersionError`, changing nothing, if a stored
  reason or decision kind is outside the new set; that guard runs before
  `_migrate_pending_unresolved` rebuilds `order_events`. A read-only connection
  accepts a version-33 store: every read works, and the next writable
  `init_schema` call migrates it.
- **Version 35** (#1762, data-foundation plan T248c; the spec's "Amendment
  2026-10-19 (#1762, #1930)", mergers stored point-in-time): adds `mergers`
  (one row per Alpaca cash, stock or stock-and-cash merger record: the
  acquiree `security_id`, the acquirer when it is in the master, acquirer
  shares per acquiree share, cash per acquiree share and three dates;
  `known_at` = the close of the first session strictly after its
  `process_date`). Purely additive, like versions 21, 23, 24 and 28: the
  migration from any earlier migratable version just creates the table and
  its identity index (`init_schema`'s DDL pass, `_MERGERS_TABLE_DDL`) and
  appends a version-35 row; no existing table or row changes. Alpaca's id is
  required (`source_action_id` is non-empty), so the identity is
  `(security_id, source_action_id, known_at)`, enforced by the unique index
  `mergers_identity`. A `CHECK` ties the rates to the kind (`cash` has
  `cash_per_share` only, `stock` `share_ratio` only, `stock_and_cash` both,
  each positive and finite) and the two stock kinds name their acquirer. The
  table joins `TABLE_NAMES` and `TABLE_PROVENANCE_VALUES` (`action` only);
  `registry.data_vintage` leaves it out (an explicit list), so a merger
  backfill stales no trial. A read-only connection accepts a version-34 store:
  every read works but a `mergers` read, which fails on the missing table, and
  the next writable `init_schema` call migrates the store.
- **Version 36** (#2143, T249b): `adjustments.kind` gains
  `merger_receipt`. The migration rebuilds `adjustments` with the widened
  `CHECK`, keeping every v35 row in insertion order and byte-identical.
  A read-only v35 store remains readable; the next writable open migrates it.
- **Version 37** (#2266, plan T280a; the paper spec's 2026-10-26 amendment
  item 4, ADR 0025): adds the append-only journal table `reconcile_breaks`
  (one row per break event: `opened`, `observed`, `auto_accepted`,
  `auto_explained`, `resolved_by_broker`, `trued_up` or `reopened`) and widens
  five closed `CHECK` sets, each value appended last: `reconciliations.status`
  gains `breaks`; `adjustments.kind` gains `auto_true_up` and `owner_true_up`;
  `decision_events.reason` and `order_events.reason` gain `skip_restricted`,
  and so does `decisions.decision` (amendment item 7: the plan writes the
  decision as `skip_restricted`). The sets only grow, so no stored row falls
  outside them; DuckDB cannot change a `CHECK` in place, so `_migrate_breaks`
  rebuilds each of the five tables through a staging table where its `CHECK`
  lacks the new value, every row kept in insertion order and byte-identical,
  and the DDL pass creates the new table. One version holds all of it. A
  read-only connection accepts a version-36 store: every read works, and the break
  readers (`store.journal.break_events_for`, `open_breaks`) return no event
  there; the next writable `init_schema` call migrates it.
- **Version 38** (plan T241; backtest spec amendment 2026-10-18, `universe
  .rank_by`): `trial_rebalances` and `paper_plans` each gain the liquidity
  intersection's record — `n_assets_intersected INTEGER` (the kept classes
  checked against the assets snapshot) and `assets_intersection_skipped
  BOOLEAN` (no snapshot was known at `t`, so the intersection was skipped).
  Additive: the migration from any earlier migratable version adds the two
  columns by `ALTER TABLE` (`_migrate_assets_intersection`), NULL on every
  existing row because those rows predate the record; the pinned DDL strings
  do not change. A read-only connection accepts a version-37 store: every read
  works (`journal.plans_for`, which names `paper_plans`'s two, reads them as
  NULL there; no read names `trial_rebalances`'s before T242), and the next
  writable `init_schema` call migrates the store.
- **Version 39** (#1976, T254): adds `spinoff_allocations`, the owner-entered
  Form 8937 basis fraction keyed by parent, child and ex-date, with revisions
  stamped at the write clock. Additive; no existing rows or tables change.
  `registry.data_vintage` excludes it, while the store maximum includes it.
- **Version 40** (#2539, T306): `sec_filing_events` and
  `sec_form4_transactions` are additive main-store tables. Reads are gated by
  `events.sec_forms_read_enabled`; read-only version-38 and version-39 stores
  serve earlier reads and fail ownership reads on the missing tables.
- **Version 41** (#2617; research-registry spec req 8 as amended
  2026-10-30): `research_results.verdict` gains `not_computable`, appended
  last, the verdict of an `ok` result whose primary statistic or interval
  bound is NaN or infinite (no evidence, never a `fail`), and
  `research_decisions.kind` gains `verdict_relabel`. The sets only grow, so no
  stored row falls outside them; DuckDB cannot change a `CHECK` in place, so
  `_migrate_not_computable` rebuilds both tables through staging tables where
  a `CHECK` lacks its value, every row kept in insertion order and
  byte-identical. Then every stored verdict whose result's primary value or
  bound is NaN or infinite is set to `not_computable` (#2658, #2660: from the
  stored values only), each relabel appended as a `verdict_relabel` decision
  and the count and run ids logged. A read-only connection
  accepts a version-40 store: every read works (no `not_computable` row can
  exist there), and the next writable `init_schema` call migrates it.
- **Version 42** (#2291, #2295): adds `snapshot_sightings` for SEC ticker
  observations awaiting rename confirmation. The migration is additive;
  existing fact rows remain untouched. `known_at` is the fetch instant, and
  the look-ahead harness truncates this table with the other dated tables.
- **Version 43** (T326): adds `delisting_reasons` as a separate fact table.
  Reason revisions are keyed to the Form 25 episode, with evidence acceptance
  stored as `reason_known_at` and checked equal to `known_at`. The migration
  is additive; it builds on version 42 and rewrites no existing row.
- **Version 44** (#2761, T355): additive `research_exposures` table and
  nullable `trial_results.n_exposure`. The probe hash may be NULL only on an
  unverified open-data record. A unique expression index treats NULL hashes
  as empty strings. Existing tables' DDL and rows are preserved.
- **Version 45** (T318, #2740): additive `filing_index` revisions and the
  `filing_index_pending`, `edgar_filers` and `edgar_index_files` state tables.
  Earlier rows and tables are unchanged; read-only version-44 stores still
  serve their existing readers.
- **Version 46** (#2813): nullable `list_position` on `filing_index` and
  `filing_index_pending`, a row's 0-based position within its SEC index file,
  so readers order an accession's rows by `(listed_on, list_position)` and
  never by rowid. Existing rows keep NULL until the next rebuild.
- **Version 47** (#2490): nullable `resume_invocations.book_id`, the book a
  `paper resume` ran for, so its `fill_cursors` row is that book's alone and
  another book's resume never moves this book's `fills(since)`. Rows written
  before 47 keep NULL (no known book): a book's collection drops their
  cursors, which only moves its read earlier.
- **Version 48** (#3076, #3053 item 6): nullable `classifications.issuer_class`,
  the issuer's class (`spac`, `bdc`, `mlp`, `foreign` or NULL) read from the
  filing evidence known at the row's `known_at` (`store.classify`, "Issuer
  class"). Added by `ALTER` after the version-26 rebuild, so the pinned
  version-4 DDL is unchanged; rows written before 48 keep NULL until
  `ingest --source edgar --rebuild-classifications` re-derives them.
- **Version 49** (#3281, T389, ADR 0029): additive `retracted_rows`, the side
  table a repair moves rows into instead of deleting them (`prices_daily`,
  `corporate_actions`, `listings`, `delistings`): the source table, its
  logical key, the whole row as text (every column, `known_at` included), the
  reason, release and rule, `retracted_at` and a `restored_at` that is NULL
  until `store.retracted_rows.restore` puts the row back. A non-fact state
  table (no `known_at` of its own), kept out of `TABLE_NAMES` so the
  look-ahead harness never truncates it and no as-of reader sees it. The
  migration creates the table and changes no row; a read-only version-48
  store opens and simply has no retraction (`store.retracted_rows` reads
  nothing there).
- **Version 50** (#4024, T425, #3526 option A, ADR 0029): the
  `retracted_rows.table_name` `CHECK` also takes `securities` and
  `successor_chains`, so `master-retract --apply` voids a never-true master row
  for every T (moves every revision of its key into `retracted_rows`, keys
  `(security_id)` and `(successor_id)`) instead of writing a forward-only
  `retracted` revision. DuckDB cannot alter a `CHECK`, so `_migrate_retracted_rows_check`
  rebuilds the table through a staging copy that keeps every row and its
  `retraction_id`. A read-only version-49 store opens as before (the old `CHECK`
  only matters to a write). Existing flag-retracted rows read unchanged.
- **Version 51** (#4050, DP4d of data processing v2, #4035): additive
  `underived_checks(run_id, cik, checked_at)`, one append-only row per CIK a
  batch judged for underived master rows, so coverage is kept when a CIK has
  nothing underived (`store.retraction`, "Per CIK"). A non-fact state table,
  in `MASTER_CHECK_TABLE_NAMES`. The migration creates it and changes no row;
  a read-only version-50 store opens and `underived_as_of` reads the latest
  run alone, as before.
- **Version 52** (#4056, DP4b, data processing v2 #4035): additive `work_units`,
  the unit ledger: one row per committed `(stage, unit_key)` with its input and
  rules digests, status (`done`, `failed`, `fenced`), the batch's run id and
  `committed_at`. A state table like `edgar_filers`, in `MASTER_CHECK_TABLE_NAMES`,
  not a fact table: no `known_at`, kept out of `TABLE_NAMES`, and not EDGAR-derived,
  so `EDGAR_SCHEMA_VERSION` is unchanged. The migration creates the table and
  changes no row; a read-only version-51 store opens and simply has no ledger
  (nothing reads it before the units path, DP5).
- **A later DDL change goes to version 53**, with its own migration and a
  note here, never a silent edit of the DDL below.

Registry tables are not fact tables: like `ingestion_runs` they carry no
`known_at`/`ingested_at`/`source`/`provenance` columns, and they are kept
out of `TABLE_NAMES` so the look-ahead harness (which truncates every
`TABLE_NAMES` fact table by `known_at`) is untouched. They are
append-only by contract (`store.registry` exposes inserts and reads
only); the only schema-level backstops are the primary keys (one
`trial_results` row per trial) and `CHECK`s on the spec's enumerated
columns (`trials.kind`, `trial_results.status`, `owner_decisions.kind`).
No foreign keys are declared, as for the fact tables; ids are assigned by
`store.registry`, not by a sequence.

Journal tables (Phase 4 spec "Data / interfaces" > Tables) are not fact
tables either: they carry `known_at` (the shared clock's reading when the
system learned or decided the fact; a broker timestamp is never a
`known_at`) and `ingested_at`, both NOT NULL with `known_at <=
ingested_at`, but no `source` or `provenance`, and they stay out of
`TABLE_NAMES`. Append-only by contract (`store.journal` exposes inserts and
reads only), so no column is filled in later. Schema-level backstops: a
primary key on each table's own id, `fills.broker_fill_id` UNIQUE, a
`CHECK` on every column the spec enumerates as a closed set (an open set,
written with "…" in the spec, gets none), `overrides.reason` non-blank
after trimming, and a positive `price` on `broker_feed` fills. A column is
NOT NULL only where the spec's rules say it always has a value; anything
conditional (a reason, a fault type, a broker id, a JSON detail) is
nullable. No foreign keys, as for the other tables; ids come from
`store.journal`.

Research-registry tables (research-registry spec "Data / interfaces" >
Tables; version 12) are not fact tables either: every row carries
`known_at TIMESTAMPTZ NOT NULL` (the write's clock: the registration, the
run's open, the result's close, the decision) and no `ingested_at`,
`source` or `provenance`, and they stay out of `TABLE_NAMES`,
`REGISTRY_TABLE_NAMES` and `JOURNAL_TABLE_NAMES`. Append-only by contract
(`store.research` exposes inserts and reads only). Schema-level backstops:
a primary key on each table's own id (on `research_results`, the run id,
so a run has one result), a `CHECK` on every column the spec enumerates
(`RESEARCH_ENUMS` and `RESEARCH_STAGES`), `verdict` on exactly the `ok`
results and a positive `n_configurations` on every `ok` result, a positive
`n_configurations_declared`, and req 2's `return` implies `touches_returns`
implies a `family`. No foreign keys; ids come from `store.research`.

Design decisions (not pinned by the spec text, recorded here because
they shape this DDL):

- **`security_id` is one per listed share class**, not one per company: a
  dual-class company (spec req 13's dual-class fixture case) has two
  `securities` rows sharing one `cik`. The security master (T8) creates
  the *first* `security_id` for a CIK from the earliest issuer filing
  (spec req 3, "earliest-filing rule"); further classes of the same
  issuer get their own `security_id` only once their own listing is
  discovered. Nothing in this module enforces "at least one row per CIK"
  or "classes share a CIK" — that invariant belongs to the master's
  write path, not the schema.
- **`securities.name` is sourced from the EDGAR filing index's company
  name at filing time** (`provenance = 'filing'`), not from the companies
  snapshot endpoint — unlike the master column-sources table's general
  "name: companies snapshot, snapshot_static" note, which still applies
  to other uses of a snapshot company name (e.g. a `listings`-level
  display name). `name` stays `NOT NULL`: every `securities` row is
  created *from* a filing, so a name is always available at insert time,
  although it may be the empty string for an index row whose name column
  is blank (#358).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final, TypedDict

import duckdb

from tradepartner.store.db import configure_connection, forget_column_types, utc_now

_log = logging.getLogger(__name__)

#: Every provenance value used anywhere in the store (spec "Definitions").
#: No single table allows all of these — see `TABLE_PROVENANCE_VALUES`.
PROVENANCE_VALUES: tuple[str, ...] = (
    "filing",
    "bar",
    "action",
    "snapshot",
    "snapshot_static",
    "release",
    "filing_name",
    "openfigi",
)

#: The provenance `CHECK` set of `_TABLE_DDL`'s three master tables at their
#: version-4 shape (spec "Data / interfaces" > Master column sources):
#: frozen with that tuple's hash pin (`test_journal_schema.py`, quant-auditor
#: review of #660/T76, PR #729). `listings` and `classifications` gained
#: `filing_name` at version 26 (#1597, T184d) by a rebuild after the DDL
#: pass (`_FILING_NAME_TABLE_DDL`, `_migrate_filing_name`), exactly as the two
#: tables gained `retracted` at version 11 (`_RETRACTION_TABLE_DDL`), so the
#: pinned DDL text never moves: `TABLE_PROVENANCE_VALUES` below is the live
#: set, this one the set the pinned DDL still creates.
_V4_MASTER_PROVENANCE: tuple[str, ...] = ("filing", "snapshot", "snapshot_static")

#: The provenance values each fact table's CHECK constraint allows, per
#: the "Data / interfaces" master column-sources table. Exposed (not just
#: baked into the DDL strings) so tests can probe "this table's rows may
#: never carry a provenance from outside its own set" without duplicating
#: the mapping.
TABLE_PROVENANCE_VALUES: dict[str, tuple[str, ...]] = {
    "securities": _V4_MASTER_PROVENANCE,
    "listings": (*_V4_MASTER_PROVENANCE, "filing_name"),
    "classifications": (*_V4_MASTER_PROVENANCE, "filing_name"),
    "delistings": ("filing",),
    "delisting_reasons": ("filing",),
    "prices_daily": ("bar",),
    "corporate_actions": ("action",),
    "facts": ("filing",),
    "statement_facts": ("filing",),
    "filing_events": ("filing",),
    "filing_index": ("filing",),
    "sec_filing_events": ("filing",),
    "sec_form4_transactions": ("filing",),
    "rates": ("release",),
    "borrow_status": ("snapshot",),
    "symbol_changes": ("action",),
    "openfigi_types": ("openfigi",),
    "successor_chains": ("filing",),
    "mergers": ("action",),
    "spinoff_allocations": ("owner",),
}

# `snapshot_sightings` belongs to TABLE_NAMES for as-of truncation, but has
# no `source` or `provenance`: it records raw fetch observations, not facts.

#: `statement_facts.basis` (#660): `reported` for an as-filed value,
#: `derived` for a `gross_profit` row the ingest computed from the stored
#: `revenue` and `cost_of_revenue` rows because the filing carried no
#: `GrossProfit` tag. A closed set, like `ORDER_EVENT_REASONS` and
#: `DECISION_REASONS` below, enforced by this table's own `CHECK` rather
#: than deferred to `health --check` (T77c).
STATEMENT_FACT_BASIS_VALUES: tuple[str, ...] = ("reported", "derived")

#: The schema version `init_schema` records on a fresh store and migrates
#: a version-2 to 11 store to. Bump and add a migration note (not
#: silent DDL edits) if the shape of a table changes after data has been
#: loaded.
#:
#: Migration notes:
#: - 2 (issue #83): `corporate_actions.announced_at TIMESTAMPTZ` (nullable),
#:   the source's announcement time, so a first-seen `known_at` earlier than
#:   the proxy is checkable. No store had ingested data at version 1, so
#:   there is no migration code: a version-1 store raises
#:   `SchemaVersionError`; rebuild it.
#: - 3 (issue #117, Phase 3 T31): the eight trial-registry tables
#:   (`REGISTRY_TABLE_NAMES`). Additive migration from version 2: the
#:   registry tables are created and a version-3 row appended; nothing else
#:   changes (module docstring, "Schema versions").
#: - 4 (issue #108): `corporate_actions` gains `source_action_id` and
#:   `cancelled`, its UNIQUE key gains `source_action_id`, and the unique
#:   index `corporate_actions_identity` holds one row per identity per
#:   `known_at`. Migration from version 2 or 3: the table is rebuilt in one
#:   transaction with every existing row kept and given `source_action_id =
#:   ''`, `cancelled = FALSE`, which is exactly its identity before (#108).
#: - 5 (Phase 4 T49): the paper-trading journal tables
#:   (`JOURNAL_TABLE_NAMES`). Additive migration from version 2, 3 or 4: the
#:   journal tables are created and a version-5 row appended; no fact or
#:   registry table changes (module docstring, "Schema versions").
#: - 6 (#332): `order_events.reason` gets a nullable closed `CHECK`
#:   (`ORDER_EVENT_REASONS`). Migration from version 5: `order_events` is
#:   rebuilt in one transaction with every row kept, refused first if a stored
#:   reason is outside the set (module docstring, "Schema versions").
#: - 7 (#377): `decisions.reason` gets a nullable closed `CHECK`
#:   (`DECISION_REASONS`). Migration from version 6 (or 5, after the version-6
#:   step): `decisions` is rebuilt in one transaction with every row kept,
#:   refused first if a stored reason is outside the set.
#: - 8 (#472): `resume_invocations.accept_rejections BOOLEAN NOT NULL` and
#:   the `resume_acceptances` table. Migration from version 7 (or 5 or 6,
#:   after their steps): `resume_invocations` is rebuilt in one transaction
#:   with every row kept and given `accept_rejections = FALSE`.
#: - 9 (#571, spec req 17): `owner_settled_unknown` joins `ORDER_EVENT_REASONS`,
#:   `settle_order` joins `overrides.kind`, and `overrides.client_order_id`
#:   (nullable, set exactly for `settle_order`). Migration from version 8 (or 5,
#:   6 or 7, after their steps): `order_events` and `overrides` are rebuilt in
#:   one transaction with every row kept, `client_order_id = NULL`.
#: - 10 (#660, T76; renumbered from 9 at ready time, T84/#714 landed version 9
#:   first): the `statement_facts` table (as-filed revenue, cost of revenue,
#:   gross profit, total assets and operating cash flow; the 2026-10-03
#:   amendment). Purely additive: the table is new, so the migration from
#:   version 5, 6, 7, 8 or 9 is just creating it and appending a version-10
#:   row; no existing table changes. Unlike every other fact table, its
#:   UNIQUE key (`cik, fact_name, period_end, period_days`) excludes
#:   `known_at`: the table holds one vintage per period for ever, never a
#:   revision (module docstring's "Schema versions" exception to the
#:   "Definitions" revision rule).
#: - 11 (#859): `securities` and `listings` gain `retracted BOOLEAN NOT NULL
#:   DEFAULT FALSE` (a retraction is a revision with it set, as
#:   `corporate_actions.cancelled`), and the non-fact `master_underived`
#:   table. `_TABLE_DDL` keeps its version-4 pin, so every store, a fresh one
#:   included, has the two tables rebuilt after the DDL pass with every row
#:   kept and `retracted = FALSE`.
#: - 12 (#926, research-registry plan T80): the five research-registry tables
#:   (`RESEARCH_TABLE_NAMES`) and `trial_results.n_research INTEGER`
#:   (nullable). Additive: the migration from version 11 (or any earlier
#:   migratable version, after its steps) creates the tables, adds the column
#:   by `ALTER TABLE` (NULL on every existing row) and appends a version-12
#:   row; no fact, journal or other registry table changes.
#: - 13 (#720, #1033, T85d): `trial_rebalances` gains the six
#:   `PROFITABILITY_REBALANCE_COLUMNS` (nullable `INTEGER`): the
#:   `profitability` family's per-rebalance `n_ranked` and its five
#:   `n_excluded_*`/`n_derived` exclusion counts. Additive, like version 12:
#:   the migration from version 12 (or any earlier migratable version, after
#:   its steps) adds the six columns by `ALTER TABLE` (NULL on every existing
#:   row, and on every `momentum` row going forward) and appends a
#:   version-13 row; no fact, journal, research or other registry table
#:   changes.
#: - 14 (#1074, #1153, T127): the `trial_rebalance_counts` table,
#:   `trial_rebalances.n_excluded_no_history` nullable, and `signals.reason`'s
#:   own prefix `CHECK`. Additive: the migration from version 13 (or any
#:   earlier migratable version, after its steps) rebuilds `signals` with
#:   every row kept, fills the counts table from the fixed count columns and
#:   appends a version-14 row (module docstring, "Schema versions").
#: - 15 (#1179, strategy-lab plan T97, version "P"): `trials.detail_level`,
#:   `trials.data_vintage`, `trials.code_tree_sha256` and
#:   `trial_results.sharpe_unit`, and the period-key rows inserted for every
#:   existing trial (module docstring, "Schema versions").
#: - 16 (#1195, strategy-lab plan T113, version "L"): the lab migration:
#:   the lab tables and the two widened enumerations
#:   (`lab_schema.apply_lab_schema`) and the `pre_lab_hypotheses`,
#:   `hypothesis_fingerprints` and `family_rules` rows for every existing
#:   hypothesis and family, on a migrating store only (module docstring,
#:   "Schema versions").
#: - 17 (#1258, ADR 0015 seams 1 to 3, plan T132): `book_id` on the eight
#:   journal tables, `position_side` on five of them and the `orders` shape
#:   columns, all defaulted. Migration from version 16 (or any earlier
#:   migratable version, after its steps): every one of the eight tables
#:   that lacks `book_id` is rebuilt with the version-17 DDL, every row kept
#:   in insertion order with the new columns at their defaults
#:   (`_migrate_expansion_seams`), after `_migrate_lab` (module docstring,
#:   "Schema versions").
#: - 18 (#1319, data-foundation plan T140b): `owner_decisions.kind` widened with
#:   `data_release` and `development_boundary`, every row kept, and the nullable
#:   `trials.development_boundary` (`_migrate_release_kinds`, on every store;
#:   module docstring, "Schema versions").
#: - 19 (#1370, paper-trading plan T154; ADR 0017 B.6): `alerts.book_id`,
#:   defaulted `main`; `alerts` rebuilt with every row kept where it lacks the
#:   column (`_migrate_alert_books`; module docstring, "Schema versions").
#: - 20 (#1388, paper-trading plan T157; ADR 0017 part E): `owner_decisions.kind`
#:   widened with `shakedown_span` and `shakedown_note`, every row kept
#:   (`_migrate_shakedown_kinds`, on every store; module docstring, "Schema
#:   versions").
#: - 21 (#1358, data-foundation plan T164b): the `filing_events` table, created
#:   by the DDL pass (`_FILING_EVENTS_TABLE_DDL`); no existing table changes
#:   (module docstring, "Schema versions").
#: - 22 (#1442, paper-trading plan T160b): `owner_decisions.kind` widened with
#:   `operations_book`, every row kept (`_migrate_operations_kinds`, on every
#:   store; module docstring, "Schema versions").
#: - 23 (#1498, data-foundation plan T169): the `rates` table, created by the
#:   DDL pass (`_RATES_TABLE_DDL`); no existing table changes (module
#:   docstring, "Schema versions").
#: - 24 (#1506, data-foundation plan T171): the `borrow_status` table, created
#:   by the DDL pass (`_BORROW_STATUS_TABLE_DDL`); no existing table changes
#:   (module docstring, "Schema versions").
#: - 25 (#1583, paper-trading plan T183): the ledger books Alpaca `FEE` cash
#:   activities (`fee_cash`). `adjustments.kind` gains `fee_cash`; `adjustments`
#:   gains `broker_activity_id` (nullable, `UNIQUE` like `fills.broker_fill_id`,
#:   so a broker fact is booked once by id); `paper_windows` gains
#:   `activities_seen_json` (nullable, the seen-set recorded at `paper start`;
#:   never part of `frozen_json` or its hash). The `kind` `CHECK` is rebuilt as
#:   version 20 rebuilt `owner_decisions` (`_migrate_fee_activities`, a staging
#:   rebuild that keeps every row; module docstring, "Schema versions").
#: - 26 (#1597, data-foundation plan T184d): `listings` and `classifications`
#:   allow `filing_name`, a ticker read from a filing's own file names
#:   (`TABLE_PROVENANCE_VALUES`). The pinned `_TABLE_DDL` keeps the version-4
#:   set (`_V4_MASTER_PROVENANCE`), so the two tables are rebuilt after the
#:   DDL pass with the wider `CHECK` (`_FILING_NAME_TABLE_DDL`,
#:   `_migrate_filing_name`), every row kept (module docstring, "Schema
#:   versions").
#: - 28 (#1506, data-foundation plan T172b): the `symbol_changes` table and
#:   its identity index, created by the DDL pass (`_SYMBOL_CHANGES_TABLE_DDL`);
#:   no existing table changes (module docstring, "Schema versions").
#: - 29 (#1813, plan T202a): `decision_events.reason` gains `skip_asset_unknown`
#:   and `skip_not_fractionable`, `order_events.reason` those two and
#:   `skip_untradable`; both tables are rebuilt (`_migrate_skip_reasons`), every
#:   row kept (module docstring, "Schema versions").
#: - 30 (#1713, T189c): additive `openfigi_types` fact table.
#: - 31 (#821, data-foundation plan T187): the `successor_chains` table,
#:   created by the DDL pass (`_SUCCESSOR_CHAINS_TABLE_DDL`); no existing
#:   table changes (module docstring, "Schema versions").
#: - 32 (plan T202b): `order_events.status` gains `pending_unresolved`;
#:   `order_events` is rebuilt (`_migrate_pending_unresolved`), every row kept
#:   (module docstring, "Schema versions").
#: - 33 (#1792, plan T210b): `trial_metrics` gains the `cost_level_kind`
#:   `CHECK` column; the table is rebuilt (`_migrate_cost_level_kind`), every
#:   row kept and backfilled `base` or `ladder` (module docstring,
#:   "Schema versions").
#: - 34 (plan T228): the short reasons and decision kinds widen the `CHECK`s of
#:   `decisions`, `decision_events` and `order_events`; the three tables are
#:   rebuilt (`_migrate_short_reasons`), every row kept (module docstring,
#:   "Schema versions").
#: - 35 (#1762, plan T248c): the `mergers` table and its identity index,
#:   created by the DDL pass (`_MERGERS_TABLE_DDL`); no existing table changes
#:   (module docstring, "Schema versions").
#: - 36 (#2143, T249b): `adjustments.kind` gains `merger_receipt`; the table
#:   is rebuilt with its widened CHECK, preserving every existing row.
#: - 37 (#2266, plan T280a): the `reconcile_breaks` journal table, and five
#:   widened `CHECK`s (`reconciliations.status` `breaks`; `adjustments.kind`
#:   `auto_true_up` and `owner_true_up`; `decisions.decision`,
#:   `decision_events.reason` and `order_events.reason` `skip_restricted`), each
#:   table rebuilt with every row.
#: - 38 (plan T241): `trial_rebalances` and `paper_plans` each gain
#:   `n_assets_intersected INTEGER` and `assets_intersection_skipped BOOLEAN`
#:   (NULL on every existing row) by `ALTER TABLE`
#:   (`_migrate_assets_intersection`); the pinned DDL strings do not change
#:   (module docstring, "Schema versions").
#: - 39 (#1976, T254): additive owner-entered `spinoff_allocations` table.
#: - 40 (#2539, T306): additive `sec_filing_events` and
#:   `sec_form4_transactions` tables, read behind
#:   `events.sec_forms_read_enabled`.
#: - 41 (#2617): `research_results.verdict` gains `not_computable` and
#:   `research_decisions.kind` `verdict_relabel`; both tables are rebuilt
#:   (`_migrate_not_computable`), every row kept, and every verdict on a
#:   non-finite stored primary relabelled `not_computable`, each with a
#:   `verdict_relabel` decision (#2658, #2660).
#: - 42 (#2291, #2295): additive `snapshot_sightings` table for pending
#:   SEC ticker observations; no existing table changes.
#: - 43 (T326): additive `delisting_reasons` fact table.
#: - 44 (#2761, T355): additive `research_exposures` table and nullable
#:   `trial_results.n_exposure`.
#: - 45 (T318, #2740): additive EDGAR filing-index fact and cursor tables.
#: - 46 (#2813): nullable `list_position` on `filing_index` and
#:   `filing_index_pending`.
#: - 47 (#2490): nullable `resume_invocations.book_id`.
#: - 48 (#3076): nullable `classifications.issuer_class`.
#: - 49 (#3281, T389): additive `retracted_rows` side table.
#: - 50 (#4024, T425, #3526 option A): `retracted_rows.table_name` also takes
#:   `securities` and `successor_chains`.
#: - 51 (#4050, DP4d): additive `underived_checks` state table.
#: - 52 (#4056, DP4b): additive `work_units` ledger (data processing v2).
#: - A later DDL change goes to version 53, with its own migration and a
#:   note here, never a silent edit of the DDL below.
CURRENT_SCHEMA_VERSION = 52

#: The last version without `delisting_reasons` (T326, version 43): the
#: `snapshot_sightings` version (#2665). A named constant, not
#: `CURRENT_SCHEMA_VERSION - 1`, so a later bump keeps a v42 store
#: opening and migrating.
_PRE_DELISTING_REASONS_VERSION = 42

#: The last version without `research_exposures` and `trial_results.n_exposure`
#: (T355, version 44): the `delisting_reasons` version. Named, never
#: `CURRENT_SCHEMA_VERSION - 1`, so a later bump keeps a v43 store migrating.
_PRE_RESEARCH_EXPOSURES_VERSION = 43

#: The last version without the EDGAR filing-index tables (T318, version 45):
#: the `research_exposures` version. Named, never `CURRENT_SCHEMA_VERSION - 1`.
_PRE_FILING_INDEX_VERSION = 44

#: The last version without `list_position` on the filing-index tables (#2813,
#: version 46): the filing-index version. Named, never `CURRENT_SCHEMA_VERSION - 1`.
_PRE_LIST_POSITION_VERSION = 45

#: The last version without `resume_invocations.book_id` (#2490, version 47):
#: the `list_position` version. Named, never `CURRENT_SCHEMA_VERSION - 1`.
_PRE_RESUME_BOOK_VERSION = 46

#: The last version without `classifications.issuer_class` (#3076, version 48):
#: the `resume_invocations.book_id` version. Named, never `CURRENT_SCHEMA_VERSION - 1`.
_PRE_ISSUER_CLASS_VERSION = 47

#: The last version without `retracted_rows` (#3281, T389, version 49): the
#: `classifications.issuer_class` version. Named, never `CURRENT_SCHEMA_VERSION - 1`.
_PRE_RETRACTED_ROWS_VERSION = 48

#: The last version whose `retracted_rows` `CHECK` lacks `securities` and
#: `successor_chains` (#4024, T425, version 50): the `retracted_rows` version.
#: Named, never `CURRENT_SCHEMA_VERSION - 1`.
_PRE_RETRACTED_MASTER_VERSION = 49

#: The last version without `underived_checks` (#4050, DP4d, version 51): the
#: widened `retracted_rows` `CHECK` version. Named, never
#: `CURRENT_SCHEMA_VERSION - 1`, so a later bump keeps a v50 store migrating.
_PRE_UNDERIVED_CHECKS_VERSION = 50

#: The last version without `work_units` (#4056, DP4b, version 52): the
#: `underived_checks` version. Named, never `CURRENT_SCHEMA_VERSION - 1`.
_PRE_WORK_UNITS_VERSION = 51

#: Last version without the owner-entered Form 8937 allocation table.
_PRE_SPINOFF_ALLOCATIONS_VERSION = 38

#: The last version without the registry (fact tables as of #83).
_PRE_REGISTRY_VERSION = 2

#: The last version without action identity (#108): the registry, and
#: `corporate_actions` still keyed by `(security_id, action_type, ex_date)`.
_PRE_ACTION_IDENTITY_VERSION = 3

#: The last version without the journal (#108's action identity and the
#: registry): read-only connections still serve fact and registry reads.
_PRE_JOURNAL_VERSION = 4

#: The last version without the `order_events.reason` `CHECK` (#332):
#: read-only connections serve every read.
_PRE_ORDER_EVENT_REASON_VERSION = 5

#: The last version without the `decisions.reason` `CHECK` (#377): read-only
#: connections serve every read.
_PRE_DECISION_REASON_VERSION = 6

#: The last version without `resume_invocations.accept_rejections` and
#: `resume_acceptances` (#472): read-only connections serve every other read.
_PRE_ACCEPT_REJECTIONS_VERSION = 7

#: The last version without `owner_settled_unknown`, `settle_order` and
#: `overrides.client_order_id` (#571): read-only connections serve every read
#: but `overrides`.
_PRE_SETTLE_ORDER_VERSION = 8

#: The last version without `statement_facts` (#660, T76; renumbered from 8,
#: T84/#714 landed version 9 first): read-only connections serve every
#: other read; a `statement_facts` read there fails on the missing table,
#: same as a journal table on a pre-journal store.
_PRE_STATEMENT_FACTS_VERSION = 9

#: The last version without `retracted` and `master_underived` (#859):
#: read-only connections serve every read; the master reads find no
#: `retracted` column (`has_retracted`) and take every row as live.
_PRE_RETRACTION_VERSION = 10

#: The last version without the research registry and `trial_results
#: .n_research` (#926, T80): read-only connections serve every other read; a
#: research read there raises `ResearchNotInitialised` (`require_research`).
_PRE_RESEARCH_VERSION = 11

#: The last version without `PROFITABILITY_REBALANCE_COLUMNS` on
#: `trial_rebalances` (#720, #1033, T85d): read-only connections serve every
#: other read; a read of the six columns there fails on the missing columns.
_PRE_PROFITABILITY_VERSION = 12

#: The last version without `trial_rebalance_counts`, with a NOT NULL
#: `trial_rebalances.n_excluded_no_history` and with `signals.reason` in
#: `JOURNAL_ENUMS` (#1153, T127): read-only connections serve every read but
#: `trial_rebalance_counts`.
_PRE_REBALANCE_COUNTS_VERSION = 13

#: The last version without the period keys, the vintage columns and
#: `trial_results.sharpe_unit` (#1179, T97): read-only connections serve every
#: read but those columns and the `*_period` metric rows.
_PRE_PERIOD_KEYS_VERSION = 14

#: The last version without the strategy-lab tables (#1195, T113; version
#: "P"): read-only connections serve every read but the lab tables.
_PRE_LAB_VERSION = 15

#: The last version without the ADR 0015 expansion-seam columns (#1258, T132,
#: version 17): read-only connections serve fact, registry and lab reads, but
#: a journal read raises `SchemaVersionError` (`store.journal.require_journal`),
#: since the eight expanded tables lack `book_id`.
_PRE_EXPANSION_SEAMS_VERSION = 16

#: The last version without the release decision kinds and
#: `trials.development_boundary` (#1319, T140b, version 18): read-only
#: connections serve every read (nothing reads the new column before T142b).
_PRE_RELEASE_VERSION = 17

#: The last version without `alerts.book_id` (#1370, T154, version 19):
#: read-only connections serve every read but `store.journal.alerts_for`
#: (which only the writing `Alerter` calls; a writer migrates first).
_PRE_ALERT_BOOKS_VERSION = 18

#: The last version without the shakedown decision kinds (#1388, T157, version
#: 20): read-only connections serve every read (no shakedown row can exist).
_PRE_SHAKEDOWN_VERSION = 19

#: The last version without `filing_events` (#1358, T164b, version 21):
#: read-only connections serve every other read; a `filing_events` read there
#: fails on the missing table, as a `statement_facts` read did at version 9.
_PRE_FILING_EVENTS_VERSION = 20

#: The last version without the `operations_book` decision kind (#1442, T160b,
#: version 22): read-only connections serve every read (no operations row can
#: exist).
_PRE_OPERATIONS_BOOK_VERSION = 21

#: The last version without `rates` (#1498, T169, version 23): read-only
#: connections serve every other read; a `rates` read there fails on the
#: missing table, as a `filing_events` read did at version 20.
_PRE_RATES_VERSION = 22

#: The last version without `borrow_status` (#1506, T171, version 24):
#: read-only connections serve every other read; a `borrow_status` read there
#: fails on the missing table, as a `rates` read did at version 22.
_PRE_BORROW_STATUS_VERSION = 23

#: The last version without the ledger's booked `FEE` activities (#1583, T183,
#: version 25): read-only connections serve every read but a reading of
#: `adjustments.broker_activity_id` or a window's `activities_seen_json` (the
#: two version-25 columns, which `_select` names and a version-24 store lacks),
#: as a `borrow_status` read failed on the missing table at version 23.
_PRE_FEE_ACTIVITIES_VERSION = 24

#: The last version without `filing_name` in the `listings` and
#: `classifications` allowed sets (#1597, T184d, version 26): read-only
#: connections serve every read, since no read depends on a table's
#: provenance `CHECK` and no `filing_name` row can exist there.
_PRE_FILING_NAME_VERSION = 25

#: The last version without the `cash_in_lieu` adjustment kind (#1627,
#: version 27): read-only connections serve every read, since no read
#: depends on the `kind` `CHECK` and no `cash_in_lieu` row can exist there.
_PRE_CASH_IN_LIEU_VERSION = 26

#: The last version without `symbol_changes` (#1506, T172b, version 28):
#: read-only connections serve every other read; a `symbol_changes` read
#: there fails on the missing table, as a `borrow_status` read did at 23.
_PRE_SYMBOL_CHANGES_VERSION = 27

#: The last version without `openfigi_types` (#1713, T189c, version 30):
#: read-only connections serve every other read.
_PRE_OPENFIGI_TYPES_VERSION = 29

#: The last version without the skip reasons (#1813, T202a, version 29):
#: read-only connections serve every read.
_PRE_SKIP_REASONS_VERSION = 28

#: The last version without `successor_chains` (#821, T187, version 31):
#: read-only connections serve every other read; a `successor_chains` read
#: there fails on the missing table, as a `symbol_changes` read did at 27.
_PRE_SUCCESSOR_CHAINS_VERSION = 30

#: The last version without the `pending_unresolved` order status (T202b,
#: version 32): read-only connections serve every read, since no read depends
#: on the status `CHECK` and no such event can exist there.
_PRE_PENDING_UNRESOLVED_VERSION = 31

#: The last version without `trial_metrics.cost_level_kind` (#1792, plan T210b,
#: version 33): read-only connections serve every read, since no read depends
#: on the column (the backtest page falls back to `base`/`ladder` by level).
_PRE_COST_LEVEL_KIND_VERSION = 32
#: The last version without the short reasons (T228, version 34): read-only
#: connections serve every read, since no read depends on the reason or
#: decision `CHECK`s and no such row can exist there.
_PRE_SHORT_REASONS_VERSION = 33

#: The last version without `mergers` (#1762, T248c, version 35): read-only
#: connections serve every other read; a `mergers` read there fails on the
#: missing table, as a `symbol_changes` read did at 27.
_PRE_MERGERS_VERSION = 34
_PRE_MERGER_RECEIPT_VERSION = 35

#: The last version without `reconcile_breaks` and the five widened break
#: `CHECK`s (#2266, T280a, version 37): read-only connections serve every read;
#: the break readers in `store.journal` find no table and return no event, since
#: no break can exist there.
_PRE_BREAKS_VERSION = 36

#: The last version without the liquidity intersection's record on
#: `trial_rebalances` and `paper_plans` (plan T241, version 38): read-only
#: connections serve every read: `journal._select` reads `paper_plans`'s two as
#: NULL where they are missing, and no read names `trial_rebalances`'s before
#: T242.
_PRE_ASSETS_INTERSECTION_VERSION = 37

# Version 39 belongs to T254; T306's additive ownership tables are version 40.
_PRE_SEC_FORMS_VERSION = 39

#: The last version without the `not_computable` research verdict and the
#: `verdict_relabel` decision kind (#2617, version 41): read-only connections
#: serve every read, since no read depends on either `CHECK` and no such row
#: can exist there.
_PRE_NOT_COMPUTABLE_VERSION = 40

#: The last version without `snapshot_sightings` (#2291, #2295, version 42).
_PRE_SNAPSHOT_SIGHTINGS_VERSION = 41


class SchemaVersionError(RuntimeError):
    """The store's `schema_version` table records a version this code has
    no migration from — it does not know that shape and refuses to
    operate on it rather than guessing."""


class SchemaMigrationRequiredError(SchemaVersionError):
    """An older writable store requires the explicit backed-up migration."""


# Only store.migrate enables this around its init_schema call. Tests replace it
# for legacy migration fixtures; there is deliberately no settings/env route.
_ALLOW_MIGRATION = False


class RegistryNotInitialised(RuntimeError):
    """A read-only connection opened a store without the trial registry
    (a version-2 store, or one never initialised). Read-only
    connections never migrate; any writing command's `init_schema` call
    does."""


class ResearchNotInitialised(RuntimeError):
    """The store has no research-registry tables: a store before version 12
    that only a read-only connection has opened (read-only connections never
    migrate).
    Raised by the research readers (`require_research`), never by
    `init_schema`, so every other read on such a store keeps working; any
    writing command's `init_schema` migrates it."""


def _common_fact_columns(provenance_values: tuple[str, ...]) -> str:
    """The four columns and two `CHECK` constraints common to every fact
    table (ADR 0003 rule 1; spec "Definitions"), with `provenance`
    restricted to `provenance_values` for this particular table."""
    provenance_list = ", ".join(f"'{value}'" for value in provenance_values)
    return f"""
    known_at TIMESTAMPTZ NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL,
    source VARCHAR NOT NULL,
    provenance VARCHAR NOT NULL,
    CHECK (provenance IN ({provenance_list})),
    CHECK (known_at <= ingested_at)
"""


_CREATE_SECURITIES = f"""
CREATE TABLE IF NOT EXISTS securities (
    security_id VARCHAR NOT NULL,
    cik VARCHAR NOT NULL,
    name VARCHAR NOT NULL,
    benchmark BOOLEAN NOT NULL DEFAULT FALSE,
    {_common_fact_columns(_V4_MASTER_PROVENANCE)},
    UNIQUE (security_id, known_at)
)
"""

_CREATE_LISTINGS = f"""
CREATE TABLE IF NOT EXISTS listings (
    security_id VARCHAR NOT NULL,
    ticker VARCHAR NOT NULL,
    exchange VARCHAR NOT NULL,
    class_title VARCHAR,
    valid_from DATE NOT NULL,
    {_common_fact_columns(_V4_MASTER_PROVENANCE)},
    UNIQUE (security_id, ticker, exchange, valid_from, known_at)
)
"""

_CREATE_SNAPSHOT_SIGHTINGS = """
CREATE TABLE IF NOT EXISTS snapshot_sightings (
    cik VARCHAR NOT NULL,
    ticker VARCHAR NOT NULL,
    exchange VARCHAR NOT NULL,
    known_at TIMESTAMPTZ NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL,
    CHECK (known_at <= ingested_at),
    UNIQUE (cik, ticker, exchange, known_at)
)
"""

_CREATE_CLASSIFICATIONS = f"""
CREATE TABLE IF NOT EXISTS classifications (
    security_id VARCHAR NOT NULL,
    sic INTEGER,
    security_type VARCHAR NOT NULL,
    rule VARCHAR NOT NULL,
    {_common_fact_columns(_V4_MASTER_PROVENANCE)},
    UNIQUE (security_id, rule, known_at)
)
"""

# filed_at is TIMESTAMPTZ (the filing's acceptance instant), so
# CAST(filed_at AS DATE) yields the UTC calendar date, which is not
# necessarily the exchange (America/New_York) trading session containing
# that instant. Deriving "the last session before this filing" (spec req
# 4) must go through the XNYS calendar (T8b's `delistings.py`), never a
# bare date cast of `filed_at`.
_CREATE_DELISTINGS = f"""
CREATE TABLE IF NOT EXISTS delistings (
    security_id VARCHAR NOT NULL,
    form VARCHAR NOT NULL,
    class_title VARCHAR NOT NULL,
    exchange VARCHAR NOT NULL,
    filed_at TIMESTAMPTZ NOT NULL,
    effective_on DATE NOT NULL,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["delistings"])},
    UNIQUE (security_id, form, class_title, exchange, filed_at, known_at)
)
"""

# Reason evidence is a revision of one Form 25 episode, never a revision of
# its listing end. The episode key is the existing delistings natural key.
_CREATE_DELISTING_REASONS = f"""
CREATE TABLE IF NOT EXISTS delisting_reasons (
    security_id VARCHAR NOT NULL,
    delisting_form VARCHAR NOT NULL,
    delisting_class_title VARCHAR NOT NULL,
    delisting_exchange VARCHAR NOT NULL,
    delisting_filed_at TIMESTAMPTZ NOT NULL,
    reason VARCHAR NOT NULL,
    reason_evidence_form VARCHAR NOT NULL,
    reason_evidence_accession VARCHAR,
    reason_source VARCHAR NOT NULL,
    reason_known_at TIMESTAMPTZ NOT NULL,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["delisting_reasons"])},
    CHECK (known_at = reason_known_at),
    CHECK (reason IN ('performance_failure', 'bankruptcy', 'merger_acquisition',
                     'voluntary_other', 'unknown')),
    CHECK (reason_source IN ('form25_provision', 'form25_text', 'eightk_item', 'unknown')),
    CHECK (reason_source = 'unknown' OR reason_evidence_accession IS NOT NULL),
    UNIQUE (security_id, delisting_form, delisting_class_title,
            delisting_exchange, delisting_filed_at, known_at)
)
"""

_DELISTING_REASONS_TABLE_DDL: tuple[str, ...] = (_CREATE_DELISTING_REASONS,)

_CREATE_PRICES_DAILY = f"""
CREATE TABLE IF NOT EXISTS prices_daily (
    security_id VARCHAR NOT NULL,
    session DATE NOT NULL,
    open DOUBLE NOT NULL,
    high DOUBLE NOT NULL,
    low DOUBLE NOT NULL,
    close DOUBLE NOT NULL,
    volume BIGINT NOT NULL,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["prices_daily"])},
    UNIQUE (security_id, session, known_at)
)
"""

# announced_at is the source's announcement time, NULL when the source
# gives none (issue #83). A first-seen row's known_at equals announced_at
# capped at the close of the session before ex_date, else that close
# (spec req 5); revisions carry it forward unchanged. The adapters enforce
# that, the table only stores it. It is evidence for the stamp, never a
# time to filter on: as-of reads use known_at only.
#
# An action's identity (#108) is `(security_id, source_action_id)` when the
# source gives a stable id, else `(security_id, action_type, ex_date)`, so a
# re-dated action (same id, new ex_date) is a revision of one event, not a
# second event. source_action_id uses '' for "the source gave no id", not
# NULL, for the same UNIQUE reason as facts.class_member below. A revision
# with cancelled = TRUE withdraws the event from its known_at on; that also
# retires the old key of an id-less re-date, whose replacement row is
# stamped at its ingested_at (spec req 5).
_CREATE_CORPORATE_ACTIONS = f"""
CREATE TABLE IF NOT EXISTS corporate_actions (
    security_id VARCHAR NOT NULL,
    action_type VARCHAR NOT NULL,
    ex_date DATE NOT NULL,
    ratio_or_amount DOUBLE NOT NULL,
    announced_at TIMESTAMPTZ,
    source_action_id VARCHAR NOT NULL DEFAULT '',
    cancelled BOOLEAN NOT NULL DEFAULT FALSE,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["corporate_actions"])},
    UNIQUE (security_id, action_type, ex_date, source_action_id, known_at)
)
"""

# One row per identity per known_at (#108), so "the latest revision" is never
# a tie. The table's UNIQUE cannot say this for an id identity, where two
# rows with one id and one known_at could differ in ex_date; DuckDB has no
# partial index, so the id-less parts collapse to '' when an id is present.
_CREATE_CORPORATE_ACTIONS_IDENTITY_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS corporate_actions_identity ON corporate_actions (
    security_id,
    source_action_id,
    (CASE WHEN source_action_id = '' THEN action_type ELSE '' END),
    (CASE WHEN source_action_id = '' THEN CAST(ex_date AS VARCHAR) ELSE '' END),
    known_at
)
"""

# class_member defaults to '' (not NULL) for an undimensioned fact:
# DuckDB's UNIQUE constraint treats NULL as distinct from every other
# NULL (confirmed by hand), so a nullable class_member would let the same
# undimensioned fact be inserted twice without tripping the UNIQUE
# constraint below. '' is not a legal XBRL class-member value, so it
# cannot collide with a real dimension.
_CREATE_FACTS = f"""
CREATE TABLE IF NOT EXISTS facts (
    security_id VARCHAR NOT NULL,
    fact_name VARCHAR NOT NULL,
    as_of_date DATE NOT NULL,
    class_member VARCHAR NOT NULL DEFAULT '',
    value DOUBLE NOT NULL,
    filing_accession VARCHAR,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["facts"])},
    UNIQUE (security_id, fact_name, as_of_date, class_member, known_at)
)
"""

# As-filed statement facts (amendment 2026-10-03, #660; spec "Data /
# interfaces" > Amendment 2026-10-03). Keyed by **cik**, never
# security_id: a statement is the issuer's, not a share class's (ADR 0003
# rule 3 is kept -- the key is the master's own cik column, never a
# ticker). The UNIQUE constraint deliberately excludes known_at (unlike
# every other fact table above): the table holds the first-accepted
# vintage of each (cik, fact_name, period_end, period_days) key for
# ever, and a later filing carrying the same key -- an identical
# comparative column or a differing restatement -- is never stored, so
# there is no revision to key on. period_start is NULL exactly when
# period_days = 0 (an instant fact, e.g. total_assets); the CHECK below
# enforces that at the schema level rather than deferring it to `health
# --check` (T77c also restates it there for a store's own confidence).
# basis is restricted to STATEMENT_FACT_BASIS_VALUES. filing_accession is
# NOT NULL (unlike facts.filing_accession above): a statement fact always
# comes from a filing, never a snapshot.
_CREATE_STATEMENT_FACTS = f"""
CREATE TABLE IF NOT EXISTS statement_facts (
    cik VARCHAR NOT NULL,
    fact_name VARCHAR NOT NULL,
    xbrl_tag VARCHAR NOT NULL,
    period_start DATE,
    period_end DATE NOT NULL,
    period_days INTEGER NOT NULL,
    value DOUBLE NOT NULL,
    unit VARCHAR NOT NULL,
    form VARCHAR NOT NULL,
    filing_accession VARCHAR NOT NULL,
    basis VARCHAR NOT NULL,
    comparative BOOLEAN NOT NULL,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["statement_facts"])},
    CHECK (basis IN ({", ".join(f"'{value}'" for value in STATEMENT_FACT_BASIS_VALUES)})),
    CHECK (
        (period_days = 0 AND period_start IS NULL)
        OR (period_days != 0 AND period_start IS NOT NULL)
    ),
    UNIQUE (cik, fact_name, period_end, period_days)
)
"""

# Filing events (amendment 2026-10-09, #1358; spec "Data / interfaces" >
# Amendment 2026-10-09). One row per filing whose form is in
# `edgar.event_forms` (8-K, 8-K/A by default) of an issuer CIK. Keyed by
# **cik**, as statement_facts is (a filing is the issuer's; the as-of read
# resolves through the master). `items` is the submissions payload's string
# verbatim ('2.02,9.01'; '' when the payload lists none, never NULL), so the
# store parses no SEC item code. `accepted_at` is the stamped acceptance and
# known_at equals it, never the index's filing date (an 8-K accepted 16:00 to
# 17:30 New York carries that session's filing date); the CHECK holds that at
# the schema level. UNIQUE (cik, accession) excludes known_at: an accession is
# EDGAR's permanent id of one submission, so the table has no revisions by
# construction, and an 8-K/A is another accession and another row.
_CREATE_FILING_EVENTS = f"""
CREATE TABLE IF NOT EXISTS filing_events (
    cik VARCHAR NOT NULL,
    accession VARCHAR NOT NULL,
    form VARCHAR NOT NULL,
    items VARCHAR NOT NULL,
    accepted_at TIMESTAMPTZ NOT NULL,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["filing_events"])},
    CHECK (known_at = accepted_at),
    UNIQUE (cik, accession)
)
"""

# T318: the first row uses the SEC acceptance stamp; later filed-on corrections
# keep that stamp and take the writer's clock as their revision known_at.
_CREATE_FILING_INDEX = f"""
CREATE TABLE IF NOT EXISTS filing_index (
    cik VARCHAR NOT NULL,
    accession VARCHAR NOT NULL,
    form VARCHAR NOT NULL,
    company_name VARCHAR NOT NULL,
    filed_on DATE NOT NULL,
    accepted_at TIMESTAMPTZ NOT NULL,
    listed_on DATE NOT NULL,
    list_position INTEGER,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["filing_index"])},
    UNIQUE (cik, accession, known_at)
)
"""

_CREATE_FILING_INDEX_PENDING = """
CREATE TABLE IF NOT EXISTS filing_index_pending (
    cik VARCHAR NOT NULL,
    accession VARCHAR NOT NULL,
    form VARCHAR NOT NULL,
    company_name VARCHAR NOT NULL,
    filed_on DATE NOT NULL,
    listed_on DATE NOT NULL,
    list_position INTEGER,
    PRIMARY KEY (cik, accession)
)
"""

_CREATE_EDGAR_FILERS = """
CREATE TABLE IF NOT EXISTS edgar_filers (
    cik VARCHAR NOT NULL PRIMARY KEY,
    first_quarter VARCHAR NOT NULL,
    last_quarter VARCHAR NOT NULL
)
"""

_CREATE_EDGAR_INDEX_FILES = """
CREATE TABLE IF NOT EXISTS edgar_index_files (
    path VARCHAR NOT NULL PRIMARY KEY,
    last_modified TIMESTAMPTZ,
    size BIGINT NOT NULL,
    sha256 VARCHAR NOT NULL,
    run_id VARCHAR NOT NULL
)
"""

_FILING_INDEX_TABLE_DDL: tuple[str, ...] = (
    _CREATE_FILING_INDEX,
    _CREATE_FILING_INDEX_PENDING,
    _CREATE_EDGAR_FILERS,
    _CREATE_EDGAR_INDEX_FILES,
)

#: Source tables a repair may retract rows from (ADR 0029).
RETRACTED_SOURCE_TABLES: tuple[str, ...] = (
    "prices_daily",
    "corporate_actions",
    "listings",
    "delistings",
    "securities",
    "successor_chains",
)

# ADR 0029 (#3281, T389): rows a repair moved out of a fact table, kept whole.
# `row_values` maps every source column to its text (`CAST(x AS VARCHAR)`), so
# any column type comes back exactly through `CAST(text AS type)`; `row_key` is
# the logical key as text (`store.retracted_rows.KEY_COLUMNS`). Not a fact
# table: no `known_at` of its own (the row's is inside `row_values`).
_CREATE_RETRACTED_ROWS = """
CREATE TABLE IF NOT EXISTS retracted_rows (
    retraction_id BIGINT NOT NULL PRIMARY KEY,
    table_name VARCHAR NOT NULL,
    row_key VARCHAR[] NOT NULL,
    row_values MAP(VARCHAR, VARCHAR) NOT NULL,
    reason VARCHAR NOT NULL,
    release VARCHAR NOT NULL,
    rule VARCHAR NOT NULL,
    retracted_at TIMESTAMPTZ NOT NULL,
    restored_at TIMESTAMPTZ,
    CHECK (table_name IN ('prices_daily', 'corporate_actions', 'listings', 'delistings',
                          'securities', 'successor_chains')),
    CHECK (reason <> '' AND release <> '' AND rule <> ''),
    CHECK (restored_at IS NULL OR restored_at >= retracted_at)
)
"""

#: The version-49 side table: listed in `MASTER_CHECK_TABLE_NAMES` (state tables), out
#: of `TABLE_NAMES` and the registry and journal tuples, so the look-ahead harness never
#: sees it.
RETRACTED_ROWS_TABLE_NAMES: tuple[str, ...] = ("retracted_rows",)
_RETRACTED_ROWS_TABLE_DDL: tuple[str, ...] = (_CREATE_RETRACTED_ROWS,)

# Ownership events keep the subject and every reporting owner separate from the
# issuer-only 8-K table. The identity excludes known_at so a re-read cannot revise it.
_CREATE_SEC_FILING_EVENTS = f"""
CREATE TABLE IF NOT EXISTS sec_filing_events (
    accession VARCHAR NOT NULL,
    form VARCHAR NOT NULL,
    accepted_at TIMESTAMPTZ NOT NULL,
    filed_date DATE NOT NULL,
    subject_cik VARCHAR NOT NULL,
    filer_cik VARCHAR NOT NULL,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["sec_filing_events"])},
    CHECK (known_at = accepted_at),
    UNIQUE (accession, subject_cik, filer_cik)
)
"""

_CREATE_SEC_FORM4_TRANSACTIONS = f"""
CREATE TABLE IF NOT EXISTS sec_form4_transactions (
    accession VARCHAR NOT NULL,
    issuer_cik VARCHAR NOT NULL,
    filer_cik VARCHAR NOT NULL,
    line_no INTEGER NOT NULL,
    is_director BOOLEAN NOT NULL,
    is_officer BOOLEAN NOT NULL,
    is_ten_percent_owner BOOLEAN NOT NULL,
    is_other BOOLEAN NOT NULL,
    transaction_date DATE NOT NULL,
    deemed_execution_date DATE,
    transaction_code VARCHAR NOT NULL,
    acquired_disposed VARCHAR NOT NULL,
    shares DECIMAL(38, 10) NOT NULL,
    price DECIMAL(38, 10),
    shares_owned_after DECIMAL(38, 10),
    ownership_form VARCHAR NOT NULL,
    security_title VARCHAR NOT NULL,
    date_of_original_submission DATE,
    accepted_at TIMESTAMPTZ NOT NULL,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["sec_form4_transactions"])},
    CHECK (known_at = accepted_at),
    CHECK (line_no >= 0),
    CHECK (acquired_disposed IN ('A', 'D')),
    UNIQUE (accession, filer_cik, line_no)
)
"""

# Rates (amendment 2026-10-11, #1498, ADR 0020; spec "Data / interfaces" >
# Amendment 2026-10-11 (#1498)). One row per (series, observation_date,
# value) of a published interest-rate series. `series` is the source's id
# verbatim (`DTB3`); `observation_date` the business day the rate is for;
# `value` the published number in the series' own unit (DTB3: percent,
# discount basis; nothing is converted here); `vintage_date` the date the
# source first served that value for that day. `known_at` is the close of
# the first XNYS session strictly after `vintage_date`
# (`adapters.rates.rate_known_at`, applied by the ingest; `health --check`
# recomputes it). UNIQUE (series, observation_date, known_at): a later
# vintage with a different value is a revision row carrying its own
# vintage's stamp; the as-of read takes the latest revision. A missing
# value (FRED's '.') is never a row.
_CREATE_RATES = f"""
CREATE TABLE IF NOT EXISTS rates (
    series VARCHAR NOT NULL,
    observation_date DATE NOT NULL,
    value DOUBLE NOT NULL,
    vintage_date DATE NOT NULL,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["rates"])},
    UNIQUE (series, observation_date, known_at)
)
"""

# Borrow status (amendment 2026-10-11, #1506, ADR 0021; spec "Data /
# interfaces" > Amendment 2026-10-11 (#1506)"). One row per Alpaca
# `us_equity` asset per *change* of its tradability and borrow flags, from
# one unfiltered `GET /v2/assets` a day. `asset_id` is Alpaca's asset UUID:
# a symbol may belong to more than one `us_equity` asset, so the id, never
# the symbol, is the key (the recorder's first file: 252 symbols with more
# than one asset). `symbol`, `exchange` and `status` are the payload's
# strings verbatim; the five flags are booleans; `borrow_status` is the
# payload's string verbatim and the empty string when the field is absent,
# never NULL. `present` is TRUE on every row written from a payload and
# FALSE on the one row written when an asset the store has is missing from
# a snapshot (its other columns carried from its last row), and a
# reappearance is a normal row. `known_at` is the fetch time
# (`adapters.borrow`, ADR 0021 point 2). UNIQUE (asset_id, known_at): a
# change, a rename, an absence and a return are each one row with its own
# fetch time. No `security_id` column: the asset's symbol maps to a
# security through the store resolver at that session, as action rows do.
_CREATE_BORROW_STATUS = f"""
CREATE TABLE IF NOT EXISTS borrow_status (
    asset_id VARCHAR NOT NULL,
    symbol VARCHAR NOT NULL,
    exchange VARCHAR NOT NULL,
    status VARCHAR NOT NULL,
    tradable BOOLEAN NOT NULL,
    marginable BOOLEAN NOT NULL,
    shortable BOOLEAN NOT NULL,
    easy_to_borrow BOOLEAN NOT NULL,
    borrow_status VARCHAR NOT NULL,
    fractionable BOOLEAN NOT NULL,
    present BOOLEAN NOT NULL,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["borrow_status"])},
    UNIQUE (asset_id, known_at)
)
"""

# Not a fact table (spec "Data / interfaces" > Tables): no known_at,
# ingested_at, source or provenance columns, and no per-fact provenance
# concept applies to an ingest job's own status row.
_CREATE_INGESTION_RUNS = """
CREATE TABLE IF NOT EXISTS ingestion_runs (
    run_id VARCHAR NOT NULL PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    status VARCHAR NOT NULL,
    source VARCHAR NOT NULL,
    mode VARCHAR NOT NULL,
    rows_added INTEGER,
    chunk_cursor VARCHAR,
    message VARCHAR
)
"""


# T172b (#1506): rename facts, with the action identity convention.
_CREATE_SYMBOL_CHANGES = f"""
CREATE TABLE IF NOT EXISTS symbol_changes (
    security_id VARCHAR NOT NULL,
    old_symbol VARCHAR NOT NULL,
    new_symbol VARCHAR NOT NULL,
    old_cusip VARCHAR NOT NULL,
    new_cusip VARCHAR NOT NULL,
    process_date DATE NOT NULL,
    source_action_id VARCHAR NOT NULL DEFAULT '',
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["symbol_changes"])},
    UNIQUE (security_id, source_action_id, old_symbol, new_symbol, process_date, known_at)
)
"""

_CREATE_SYMBOL_CHANGES_IDENTITY_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS symbol_changes_identity ON symbol_changes (
    security_id,
    source_action_id,
    (CASE WHEN source_action_id = '' THEN old_symbol ELSE '' END),
    (CASE WHEN source_action_id = '' THEN new_symbol ELSE '' END),
    (CASE WHEN source_action_id = '' THEN CAST(process_date AS VARCHAR) ELSE '' END),
    known_at
)
"""

# T248c (#1762): merger facts. Alpaca's id is required, so the identity is the
# acquiree, the id and the stamp; one `CHECK` ties the two rates to the kind.
_CREATE_MERGERS = f"""
CREATE TABLE IF NOT EXISTS mergers (
    security_id VARCHAR NOT NULL,
    kind VARCHAR NOT NULL,
    acquirer_security_id VARCHAR,
    acquiree_symbol VARCHAR NOT NULL,
    acquiree_cusip VARCHAR NOT NULL,
    acquirer_symbol VARCHAR NOT NULL,
    acquirer_cusip VARCHAR NOT NULL,
    share_ratio DOUBLE,
    cash_per_share DOUBLE,
    effective_date DATE NOT NULL,
    process_date DATE NOT NULL,
    payable_date DATE,
    source_action_id VARCHAR NOT NULL,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["mergers"])},
    CHECK (source_action_id <> ''),
    CHECK (kind IN ('cash', 'stock', 'stock_and_cash')),
    CHECK (kind = 'cash' OR acquirer_security_id IS NOT NULL),
    CHECK (
        (share_ratio IS NOT NULL) = (kind IN ('stock', 'stock_and_cash'))
        AND (cash_per_share IS NOT NULL) = (kind IN ('cash', 'stock_and_cash'))
    ),
    CHECK (share_ratio IS NULL OR (share_ratio > 0 AND isfinite(share_ratio))),
    CHECK (cash_per_share IS NULL OR (cash_per_share > 0 AND isfinite(cash_per_share)))
)
"""

_CREATE_MERGERS_IDENTITY_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS mergers_identity ON mergers (
    security_id,
    source_action_id,
    known_at
)
"""

_CREATE_OPENFIGI_TYPES = f"""
CREATE TABLE IF NOT EXISTS openfigi_types (
    security_id VARCHAR NOT NULL,
    ticker VARCHAR NOT NULL,
    figi VARCHAR NOT NULL,
    composite_figi VARCHAR NOT NULL,
    share_class_figi VARCHAR NOT NULL,
    security_type VARCHAR NOT NULL,
    security_type2 VARCHAR NOT NULL,
    market_sector VARCHAR NOT NULL,
    name VARCHAR NOT NULL,
    exch_code VARCHAR NOT NULL,
    mapped BOOLEAN NOT NULL,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["openfigi_types"])},
    UNIQUE (security_id, known_at)
)
"""

_CREATE_SCHEMA_VERSION = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL
)
"""

# T187 (#821): one live row per chained successor, the append-only master
# shape (`known_at`, `ingested_at`, `source`, `provenance`) plus the #859
# retraction flag. A row's `known_at` is always its evidence stamp: the latest
# of the four (the 8-K12B's acceptance, the successor's `securities` row, its
# first listing row under the predecessor's ticker and the predecessor's last
# listing row). A write that differs from the live chain (another
# predecessor, accession, form or stamp, earlier, later or the same) writes,
# at the run's clock, a retraction of the live row (`retracted = TRUE`,
# `known_at` and `ingested_at` the clock, `withdrawn_known_at` the withdrawn
# row's stamp) and the derived row (`known_at` its evidence stamp,
# `ingested_at` the clock). The **live chain** is the successor's unretracted
# row with the greatest `ingested_at`, unless a retraction was written after
# it, so every newer revision supersedes every earlier one by construction and
# at most one row is ever live. **A read at `t`** gives the live chain when
# its `known_at <= t`, and nothing otherwise: the corrected history the
# successor's listing rows give (a restamp moves them by UPDATE, T166b), so
# after a move to a later stamp the chain reads absent at every `t` before it,
# exactly where its listing row does, and `chain_known_at_ge_successor_rows`
# holds at every read. A truncation of the store to `known_at <= T` is
# invariant for a chain never moved; a moved one reads as corrected, never as
# first stored. `registry.data_vintage` counts a retraction at every cutoff
# from its `withdrawn_known_at`, the reads it changes. `evidence_form` is one
# of the four successor-issuer forms. A run writes one row of each kind per
# successor, so `UNIQUE (successor_id, ingested_at, retracted)` holds.
_CREATE_SUCCESSOR_CHAINS = f"""
CREATE TABLE IF NOT EXISTS successor_chains (
    predecessor_id VARCHAR NOT NULL,
    successor_id VARCHAR NOT NULL,
    evidence_accession VARCHAR NOT NULL,
    evidence_form VARCHAR NOT NULL,
    retracted BOOLEAN NOT NULL DEFAULT FALSE,
    withdrawn_known_at TIMESTAMPTZ,
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["successor_chains"])},
    UNIQUE (successor_id, ingested_at, retracted)
)
"""

# Owner-entered Form 8937 fractions. Each revision is an append-only row at
# the owner's actual write clock; the spin-off date is only the natural key.
_CREATE_SPINOFF_ALLOCATIONS = f"""
CREATE TABLE IF NOT EXISTS spinoff_allocations (
    parent_security_id VARCHAR NOT NULL,
    child_security_id VARCHAR NOT NULL,
    ex_date DATE NOT NULL,
    basis_allocation DOUBLE NOT NULL CHECK (basis_allocation BETWEEN 0 AND 1),
    {_common_fact_columns(TABLE_PROVENANCE_VALUES["spinoff_allocations"])},
    UNIQUE (parent_security_id, child_security_id, ex_date, known_at)
)
"""
_SPINOFF_ALLOCATIONS_TABLE_DDL: tuple[str, ...] = (_CREATE_SPINOFF_ALLOCATIONS,)

#: The fact tables plus ingestion and schema bookkeeping. Non-fact EDGAR
#: cursor tables are in `MASTER_CHECK_TABLE_NAMES` for store inventory and
#: excluded here so the truncation harness filters only `known_at` tables.
TABLE_NAMES: tuple[str, ...] = (
    "securities",
    "listings",
    "snapshot_sightings",
    "classifications",
    "delistings",
    "delisting_reasons",
    "prices_daily",
    "corporate_actions",
    "facts",
    "statement_facts",
    "filing_events",
    "filing_index",
    "sec_filing_events",
    "sec_form4_transactions",
    "rates",
    "borrow_status",
    "symbol_changes",
    "openfigi_types",
    "successor_chains",
    "mergers",
    "spinoff_allocations",
    "ingestion_runs",
    "schema_version",
)

#: Frozen at version 4 (#108's `corporate_actions` on top of #83's fact
#: tables) and pinned by hash in `tests/store/test_journal_schema.py` and
#: `tests/store/test_registry_schema.py` -- quant-auditor review of #660/T76
#: (PR #729): a *new* fact table must never be folded into this tuple, since
#: the pin exists precisely so this blob never has to change again; it gets
#: its own tuple and its own pin instead (`_STATEMENT_FACTS_TABLE_DDL` below,
#: added to version 10).
_TABLE_DDL: tuple[str, ...] = (
    _CREATE_SECURITIES,
    _CREATE_LISTINGS,
    _CREATE_CLASSIFICATIONS,
    _CREATE_DELISTINGS,
    _CREATE_PRICES_DAILY,
    _CREATE_CORPORATE_ACTIONS,
    _CREATE_CORPORATE_ACTIONS_IDENTITY_INDEX,
    _CREATE_FACTS,
    _CREATE_INGESTION_RUNS,
    _CREATE_SCHEMA_VERSION,
)

_SNAPSHOT_SIGHTINGS_TABLE_DDL: tuple[str, ...] = (_CREATE_SNAPSHOT_SIGHTINGS,)

#: `statement_facts` (#660, T76), added at version 10: its own tuple rather
#: than folded into `_TABLE_DDL` above, so that tuple's version-4 pin never
#: has to move again (quant-auditor review of PR #729). Pinned by hash in
#: `tests/store/test_schema.py`; a later edit of this table's DDL goes to
#: the next schema version with its own migration, exactly as `_TABLE_DDL`
#: itself is guarded.
_STATEMENT_FACTS_TABLE_DDL: tuple[str, ...] = (_CREATE_STATEMENT_FACTS,)

#: `filing_events` (#1358, T164b), added at version 21: its own tuple, as
#: `_STATEMENT_FACTS_TABLE_DDL` is, so no earlier pin moves. Pinned by hash in
#: `tests/store/test_schema.py`; a later edit of this DDL goes to the next
#: schema version with its own migration.
_FILING_EVENTS_TABLE_DDL: tuple[str, ...] = (_CREATE_FILING_EVENTS,)
_SEC_FORMS_TABLE_DDL: tuple[str, ...] = (
    _CREATE_SEC_FILING_EVENTS,
    _CREATE_SEC_FORM4_TRANSACTIONS,
)

#: `rates` (#1498, T169), added at version 23: its own tuple, as
#: `_FILING_EVENTS_TABLE_DDL` is, so no earlier pin moves. Pinned by hash in
#: `tests/store/test_schema.py`; a later edit of this DDL goes to the next
#: schema version with its own migration.
_RATES_TABLE_DDL: tuple[str, ...] = (_CREATE_RATES,)

#: `borrow_status` (#1506, T171), added at version 24: its own tuple, as
#: `_FILING_EVENTS_TABLE_DDL` and `_RATES_TABLE_DDL` are, so no earlier pin
#: moves. Pinned by hash in `tests/store/test_schema.py`; a later edit of
#: this DDL goes to the next schema version with its own migration.
_BORROW_STATUS_TABLE_DDL: tuple[str, ...] = (_CREATE_BORROW_STATUS,)

_SYMBOL_CHANGES_TABLE_DDL: tuple[str, ...] = (
    _CREATE_SYMBOL_CHANGES,
    _CREATE_SYMBOL_CHANGES_IDENTITY_INDEX,
)
_OPENFIGI_TYPES_TABLE_DDL: tuple[str, ...] = (_CREATE_OPENFIGI_TYPES,)

#: `mergers` (#1762, T248c), added at version 35: its own tuple, as
#: `_SYMBOL_CHANGES_TABLE_DDL` is, so no earlier pin moves. Pinned by hash in
#: `tests/store/test_schema.py`; a later edit of this DDL goes to the next
#: schema version with its own migration.
_MERGERS_TABLE_DDL: tuple[str, ...] = (_CREATE_MERGERS, _CREATE_MERGERS_IDENTITY_INDEX)

#: `successor_chains` (#821, T187), added at version 31: its own tuple, as
#: `_SYMBOL_CHANGES_TABLE_DDL` is, so no earlier pin moves. Pinned by hash in
#: `tests/store/test_schema.py`; a later edit of this DDL goes to the next
#: schema version with its own migration.
_SUCCESSOR_CHAINS_TABLE_DDL: tuple[str, ...] = (_CREATE_SUCCESSOR_CHAINS,)

#: The master tables a retraction can withdraw a row from (#859): each gains
#: `retracted` at version 11.
RETRACTABLE_TABLES: tuple[str, ...] = ("securities", "listings")

#: The version-11 `securities` and `listings` (#859): the version-4 shape plus
#: `retracted`, as #108 gave `corporate_actions` its `cancelled`. A row with
#: `retracted = TRUE` is a revision that withdraws its key from its own
#: `known_at` on. `_TABLE_DDL` keeps the version-4 shape (its pin), so
#: `init_schema` rebuilds the two tables into these after its DDL pass.
_RETRACTION_TABLE_DDL: dict[str, str] = {
    table: ddl.replace(
        "    UNIQUE (",
        "    retracted BOOLEAN NOT NULL DEFAULT FALSE,\n    UNIQUE (",
        1,
    )
    for table, ddl in (("securities", _CREATE_SECURITIES), ("listings", _CREATE_LISTINGS))
}

#: The version-26 `listings` and `classifications` (#1597, T184d; spec
#: "Amendment 2026-10-12 (#1597)"): each table's pinned version-4 DDL —
#: `listings`'s as version 11 left it, so it already carries `retracted` —
#: with `filing_name` added to the provenance `CHECK`, so a store migrating
#: from any earlier version ends at one shape whichever step rebuilds last.
#: `_migrate_filing_name` rebuilds the two tables from these after the DDL
#: pass and `_migrate_retracted`, every row kept in insertion order and
#: byte-identical (the `CHECK` only widens, so no stored row can be refused).
_FILING_NAME_TABLE_DDL: dict[str, str] = {
    table: ddl.replace(
        _common_fact_columns(_V4_MASTER_PROVENANCE),
        _common_fact_columns(TABLE_PROVENANCE_VALUES[table]),
        1,
    )
    for table, ddl in (
        ("listings", _RETRACTION_TABLE_DDL["listings"]),
        ("classifications", _CREATE_CLASSIFICATIONS),
    )
}


def has_retracted(conn: duckdb.DuckDBPyConnection, table: str) -> bool:
    """Whether `table` has the version-11 `retracted` column. A store a
    read-only connection opened below version 11 lacks it, and holds no
    retraction, so its reads take every row as live (#859)."""
    found = conn.execute(
        "SELECT count(*) FROM duckdb_columns() WHERE database_name = current_database() "
        "AND schema_name = current_schema() AND table_name = ? AND column_name = 'retracted'",
        [table],
    ).fetchone()
    return found is not None and found[0] > 0


#: `master_underived` (#859, version 11): per master check (an EDGAR ingest
#: chunk or a `master-retract` run), each stored `securities` or `listings`
#: row the current rules no longer derive. Not a fact table: like
#: `ingestion_runs` it records a job's finding, has no `known_at` of its own,
#: and no as-of read path touches it; `health` reads it for
#: `underived_master_rows`. `run_id` is the check's `ingestion_runs` row,
#: `recorded_at` the check's clock (tz-aware UTC), `known_at` the stored
#: row's. `ticker`, `exchange` and `valid_from` are NULL for a `securities`
#: row.
_CREATE_MASTER_UNDERIVED = """
CREATE TABLE IF NOT EXISTS master_underived (
    run_id VARCHAR NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL,
    table_name VARCHAR NOT NULL,
    security_id VARCHAR NOT NULL,
    ticker VARCHAR,
    exchange VARCHAR,
    valid_from DATE,
    known_at TIMESTAMPTZ NOT NULL,
    CHECK (table_name IN ('securities', 'listings')),
    CHECK ((table_name = 'listings') = (valid_from IS NOT NULL))
)
"""

#: Non-fact state tables (`master_underived` from version 11, EDGAR index
#: cursor state from T318). Kept out of `TABLE_NAMES` because the look-ahead
#: harness truncates only tables with `known_at`.
MASTER_CHECK_TABLE_NAMES: tuple[str, ...] = (
    "master_underived",
    "filing_index_pending",
    "edgar_filers",
    "edgar_index_files",
    "retracted_rows",  # version 49, ADR 0029: rows a repair moved out of a fact table
    "underived_checks",  # version 51, DP4d: the CIKs each underived check covered
    "work_units",  # version 52, #4035 DP4b: the unit ledger, current state only
)

#: One row per CIK a batch judged for underived master rows (#4050, DP4d;
#: `store.retraction`, "Per CIK"): the batch's `ingestion_runs` id, the CIK,
#: and the check's clock (tz-aware UTC). Append-only; no `known_at`, no as-of
#: read of the master reads it.
_CREATE_UNDERIVED_CHECKS = """
CREATE TABLE IF NOT EXISTS underived_checks (
    run_id VARCHAR NOT NULL,
    cik VARCHAR NOT NULL,
    checked_at TIMESTAMPTZ NOT NULL,
    UNIQUE (run_id, cik)
)
"""
_MASTER_UNDERIVED_TABLE_DDL: tuple[str, ...] = (_CREATE_MASTER_UNDERIVED,)
#: Version 51's own tuple, so the pinned version-11 master DDL text is unchanged.
_UNDERIVED_CHECKS_TABLE_DDL: tuple[str, ...] = (_CREATE_UNDERIVED_CHECKS,)

# Data processing v2 (#4035 "Data / interfaces", DP4b): the unit ledger. One row per
# committed unit, replaced in place in its batch's transaction; history lives on the
# batch's `ingestion_runs` row. `input_digest` is 16 hex, or a sentinel
# (`store.work_units.UNKNOWN_DIGEST`, `RETRY_DIGEST`) that is never current.
_CREATE_WORK_UNITS = """
CREATE TABLE IF NOT EXISTS work_units (
    stage VARCHAR NOT NULL,
    unit_key VARCHAR NOT NULL,
    input_digest VARCHAR NOT NULL,
    rules_digest VARCHAR NOT NULL,
    status VARCHAR NOT NULL CHECK (status IN ('done', 'failed', 'fenced')),
    rows_written BIGINT NOT NULL,
    run_id VARCHAR NOT NULL,
    committed_at TIMESTAMPTZ NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    last_error VARCHAR,
    PRIMARY KEY (stage, unit_key)
)
"""

#: The version-52 state table: listed in `MASTER_CHECK_TABLE_NAMES` (state tables),
#: out of `TABLE_NAMES` (no `known_at`) and of the registry and journal tuples.
WORK_UNITS_TABLE_NAMES: tuple[str, ...] = ("work_units",)
_WORK_UNITS_TABLE_DDL: tuple[str, ...] = (_CREATE_WORK_UNITS,)


# Trial registry (schema version 3; Phase 3 spec "Data / interfaces" >
# Tables). Not fact tables: no known_at, like ingestion_runs. Every JSON
# payload is VARCHAR because extension auto-load is disabled
# (`configure_connection`), so the json extension is never available.
_CREATE_HYPOTHESES = """
CREATE TABLE IF NOT EXISTS hypotheses (
    hypothesis_id BIGINT NOT NULL PRIMARY KEY,
    slug VARCHAR NOT NULL,
    family VARCHAR NOT NULL,
    title VARCHAR NOT NULL,
    doc_path VARCHAR NOT NULL,
    doc_sha256 VARCHAR NOT NULL,
    params_json VARCHAR NOT NULL,
    params_sha256 VARCHAR NOT NULL,
    in_sample_start DATE NOT NULL,
    holdout_start DATE NOT NULL,
    holdout_end DATE NOT NULL,
    registered_at TIMESTAMPTZ NOT NULL,
    registered_by VARCHAR NOT NULL
)
"""

# No CHECK on the window: a refused window (start after end, or outside
# the in-sample range) is still a trial and must be recorded. code_dirty
# is NULL when code_version is 'unknown' (outside a git checkout);
# store_max_ingested_at is NULL on a store with no fact rows. The two
# session columns hold the requested window dates as given; data_cutoff
# (the close of the end session) is NULL when the requested end cannot
# be resolved on the trading calendar, so that refusal still leaves a
# trials row.
_CREATE_TRIALS = """
CREATE TABLE IF NOT EXISTS trials (
    trial_id BIGINT NOT NULL PRIMARY KEY,
    hypothesis_id BIGINT NOT NULL,
    kind VARCHAR NOT NULL,
    started_at TIMESTAMPTZ NOT NULL,
    start_session DATE NOT NULL,
    end_session DATE NOT NULL,
    data_cutoff TIMESTAMPTZ,
    store_max_ingested_at TIMESTAMPTZ,
    code_version VARCHAR NOT NULL,
    code_dirty BOOLEAN,
    synthetic BOOLEAN NOT NULL,
    holdout_repeat BOOLEAN NOT NULL DEFAULT FALSE,
    holdout_reason VARCHAR,
    gap_override_reason VARCHAR,
    run_by VARCHAR NOT NULL,
    note VARCHAR,
    CHECK (kind IN ('in_sample', 'holdout', 'tracking'))
)
"""

# One row per trial: a trial's outcome is this row, never an update of
# `trials`. The statistics are NULL on any status other than ok.
_CREATE_TRIAL_RESULTS = """
CREATE TABLE IF NOT EXISTS trial_results (
    trial_id BIGINT NOT NULL PRIMARY KEY,
    finished_at TIMESTAMPTZ NOT NULL,
    status VARCHAR NOT NULL,
    message VARCHAR,
    n_trials INTEGER,
    sharpe_variance DOUBLE,
    sr_star DOUBLE,
    psr_zero DOUBLE,
    dsr DOUBLE,
    sharpe_variance_excess DOUBLE,
    sr_star_excess DOUBLE,
    psr_zero_excess DOUBLE,
    dsr_excess DOUBLE,
    dsr_basis VARCHAR,
    red_flag BOOLEAN,
    gap_max_count_share DOUBLE,
    gap_max_size_share DOUBLE,
    CHECK (status IN ('ok', 'failed', 'refused_window', 'refused_holdout', 'refused_gap'))
)
"""

# value is NULL where a metric does not apply (`*_excess_spy` for SPY).
_CREATE_TRIAL_METRICS = """
CREATE TABLE IF NOT EXISTS trial_metrics (
    trial_id BIGINT NOT NULL,
    series VARCHAR NOT NULL,
    cost_per_side_bps DOUBLE NOT NULL,
    metric VARCHAR NOT NULL,
    value DOUBLE,
    UNIQUE (trial_id, series, cost_per_side_bps, metric)
)
"""

#: `trial_metrics`'s `cost_level_kind` values (spec amendment 2026-10-18,
#: #1792, item 2; version 33): `base` is the trial's `costs.per_side_bps`,
#: `ladder` a sensitivity level the run also evaluated, and `measured` the one
#: extra level `backtest --measured-cost-bps` adds (never in N, V or DSR).
COST_LEVEL_KINDS: Final = ("base", "ladder", "measured")

#: `trial_metrics` with the version-33 `cost_level_kind` column
#: (`_migrate_cost_level_kind`); the pinned `_REGISTRY_TABLE_DDL` keeps its
#: version-4 shape, so a fresh store is rebuilt empty here too. The `UNIQUE` is
#: unchanged. `DEFAULT 'base'` matches `registry.MetricRow.cost_level_kind`'s
#: default: every write names the kind, and a row built without it (a rewrite of
#: a base-level metric, as the pre-#1792 test helpers insert) reads as the base
#: level.
_COST_LEVEL_KIND_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS trial_metrics (
    trial_id BIGINT NOT NULL,
    series VARCHAR NOT NULL,
    cost_per_side_bps DOUBLE NOT NULL,
    cost_level_kind VARCHAR NOT NULL DEFAULT 'base',
    metric VARCHAR NOT NULL,
    value DOUBLE,
    CHECK (cost_level_kind IN ('base', 'ladder', 'measured')),
    UNIQUE (trial_id, series, cost_per_side_bps, metric)
)
"""

#: The JSON path to a stored hypothesis's base cost level inside its flat
#: `params_json` (its key is the dotted `registry.BASE_COST_KEY`,
#: `costs.per_side_bps`), used by `_migrate_cost_level_kind` to backfill
#: `base` versus `ladder` without importing `store.registry`.
_BASE_COST_JSON_PATH: Final = '$."costs.per_side_bps"'

_CREATE_TRIAL_REBALANCES = """
CREATE TABLE IF NOT EXISTS trial_rebalances (
    trial_id BIGINT NOT NULL,
    cost_per_side_bps DOUBLE NOT NULL,
    session DATE NOT NULL,
    fill_session DATE NOT NULL,
    n_universe INTEGER NOT NULL,
    n_static_listings INTEGER NOT NULL,
    n_targets INTEGER NOT NULL,
    turnover DOUBLE NOT NULL,
    cost_paid DOUBLE NOT NULL,
    gap_count_share DOUBLE,
    gap_size_share DOUBLE,
    n_missing_fill INTEGER NOT NULL,
    n_delisting_exits INTEGER NOT NULL,
    n_stale_exits INTEGER NOT NULL,
    n_excluded_no_history INTEGER NOT NULL,
    n_dropped_dividends INTEGER NOT NULL,
    n_late_dividends INTEGER NOT NULL,
    UNIQUE (trial_id, cost_per_side_bps, session)
)
"""

# cash is NULL for a benchmark series, which holds no cash account.
_CREATE_TRIAL_EQUITY = """
CREATE TABLE IF NOT EXISTS trial_equity (
    trial_id BIGINT NOT NULL,
    series VARCHAR NOT NULL,
    cost_per_side_bps DOUBLE NOT NULL,
    session DATE NOT NULL,
    equity DOUBLE NOT NULL,
    cash DOUBLE,
    UNIQUE (trial_id, series, cost_per_side_bps, session)
)
"""

# Base cost level only (targets are identical across levels). fill_price
# and shares are NULL for a missing fill.
_CREATE_TRIAL_WEIGHTS = """
CREATE TABLE IF NOT EXISTS trial_weights (
    trial_id BIGINT NOT NULL,
    fill_session DATE NOT NULL,
    security_id VARCHAR NOT NULL,
    target_weight DOUBLE NOT NULL,
    fill_price DOUBLE,
    shares DOUBLE,
    UNIQUE (trial_id, fill_session, security_id)
)
"""

_CREATE_OWNER_DECISIONS = """
CREATE TABLE IF NOT EXISTS owner_decisions (
    decision_id BIGINT NOT NULL PRIMARY KEY,
    made_at TIMESTAMPTZ NOT NULL,
    kind VARCHAR NOT NULL,
    hypothesis_id BIGINT,
    trial_id BIGINT,
    values_json VARCHAR NOT NULL,
    reason VARCHAR NOT NULL,
    CHECK (kind IN ('gap_signoff', 'gap_override', 'holdout_spend'))
)
"""

#: The strategy-lab tables (`lab_schema.LAB_TABLE_NAMES`, which imports this
#: module, so the names are repeated here; a test pins the equality). Created
#: by the version-16 migration on a migrating store only, never on a fresh one
#: (module docstring, "Schema versions").
_LAB_TABLE_NAMES: tuple[str, ...] = (
    "family_rules",
    "sweeps",
    "sweep_variants",
    "hypothesis_fingerprints",
    "pre_lab_hypotheses",
    "sweep_runs",
    "sweep_trials",
    "store_markers",
)

#: The trial-registry tables: the eight added at schema version 3, then the
#: lab tables (version 16, strategy-lab spec "Data / interfaces" > Tables),
#: disjoint from `TABLE_NAMES` so the look-ahead harness never sees them. A
#: fresh store has the first eight only (no lab tables, plan choice 2).
REGISTRY_TABLE_NAMES: tuple[str, ...] = (
    "hypotheses",
    "trials",
    "trial_results",
    "trial_metrics",
    "trial_rebalances",
    "trial_equity",
    "trial_weights",
    "owner_decisions",
    *_LAB_TABLE_NAMES,
)

_REGISTRY_TABLE_DDL: tuple[str, ...] = (
    _CREATE_HYPOTHESES,
    _CREATE_TRIALS,
    _CREATE_TRIAL_RESULTS,
    _CREATE_TRIAL_METRICS,
    _CREATE_TRIAL_REBALANCES,
    _CREATE_TRIAL_EQUITY,
    _CREATE_TRIAL_WEIGHTS,
    _CREATE_OWNER_DECISIONS,
)

#: The generic per-rebalance counts table (version 14, #1153, T127; ADR 0014
#: point 3): one row per count name a rebalance's plan reports, written once
#: per rebalance at the trial's base cost level (a plan's counts are the same
#: at every level, as `trial_weights` assumes). A registry table by role, kept
#: out of the version-3 `REGISTRY_TABLE_NAMES` and `_REGISTRY_TABLE_DDL`,
#: whose pin never moves, as `statement_facts` is kept out of `_TABLE_DDL`.
REBALANCE_COUNTS_TABLE_NAME = "trial_rebalance_counts"

_CREATE_TRIAL_REBALANCE_COUNTS = """
CREATE TABLE IF NOT EXISTS trial_rebalance_counts (
    trial_id BIGINT NOT NULL,
    session DATE NOT NULL,
    name VARCHAR NOT NULL,
    value INTEGER NOT NULL,
    UNIQUE (trial_id, session, name)
)
"""

_REBALANCE_COUNTS_TABLE_DDL: tuple[str, ...] = (_CREATE_TRIAL_REBALANCE_COUNTS,)


# Paper-trading journal (schema version 5; Phase 4 spec "Data / interfaces"
# > Tables and module docstring). Every JSON payload is VARCHAR, as in the
# registry. Money and quantities are DOUBLE (fractional shares).
_JOURNAL_TIMESTAMPS = """
    known_at TIMESTAMPTZ NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL,
    CHECK (known_at <= ingested_at)
"""


SIDES: tuple[str, ...] = ("buy", "sell")

#: The one book every journal row written before T133 belongs to (ADR 0015
#: seam 1, plan T132): the `book_id` columns' default and the migration's
#: backfill. T133 makes every writer pass the window's own book, so the
#: default is dead after it.
DEFAULT_BOOK_ID = "main"

#: The position a lot, disposal, position mark, decision or order closes or
#: opens (ADR 0015 seam 2, plan T132). `SIDES` stays `buy`/`sell`, so an
#: order's intent is the pair (`side`, `position_side`); every row written
#: before the shorting ADR is `LONG`.
POSITION_SIDES: tuple[str, ...] = ("long", "short")
LONG = "long"


class OrderShapeDefaults(TypedDict):
    """The five `orders` shape columns ADR 0015 seam 3 reserves, each with the
    default its DDL column and its journal row-type field take (plan T132). The
    DDL is generated from this mapping, so the two can never drift."""

    order_type: str
    time_in_force: str
    asset_class: str
    order_class: str
    multiplier: int


#: `orders`' five defaulted shape columns (ADR 0015 seam 3, plan T132):
#: `limit_price`, `stop_price` and `parent_order_id` are nullable and take
#: no default, and none of the eight carries a `CHECK` (T135b's refusal is
#: the guard; a `CHECK` would cost a rebuild when the first other kind is
#: allowed).
ORDER_SHAPE_DEFAULTS: OrderShapeDefaults = {
    "order_type": "market",
    "time_in_force": "day",
    "asset_class": "us_equity",
    "order_class": "simple",
    "multiplier": 1,
}

#: `order_events.reason` of the `cancel_requested` (and `cancel_failed`) event the
#: halt path journals before each cancel call.
HALT_REASON = "halt"
#: `order_events.reason` of the terminal `cancelled` event `paper resume` journals
#: for a `pending` order the broker never received.
NOT_RECEIVED_REASON = "not_received"
#: `order_events.reason` of the terminal `cancelled` event `paper settle` journals
#: for an order the owner settles without a fill (spec req 17, #571).
OWNER_SETTLED_UNKNOWN_REASON = "owner_settled_unknown"
#: `order_events.reason` and `decision_events.reason` of an order the plan does
#: not place because its name is restricted by an open material break (version
#: 37; the paper spec's 2026-10-26 #2266 amendment, item 7).
SKIP_RESTRICTED_REASON = "skip_restricted"
#: Every `order_events.reason` the spec names (#332, #571; `skip_restricted`
#: appended last at version 37). `plan.decision_state`
#: keeps a buy open on these exact spellings, so the column is a closed set.
ORDER_EVENT_REASONS: tuple[str, ...] = (
    HALT_REASON,
    NOT_RECEIVED_REASON,
    OWNER_SETTLED_UNKNOWN_REASON,
    "skip_asset_unknown",
    "skip_not_fractionable",
    "skip_untradable",
    "skip_not_borrowable",
    "skip_short_price",
    SKIP_RESTRICTED_REASON,
)
#: Every `decision_events.reason` the spec names (version 29, #1813): the two
#: new skip reasons come last, then version 37's `skip_restricted`.
DECISION_EVENT_REASONS: tuple[str, ...] = (
    "skip_below_one_share",
    "skip_untradable",
    "skip_below_minimum",
    "skip_delisted",
    "dust",
    "untradable",
    "unfunded",
    "skip_asset_unknown",
    "skip_not_fractionable",
    "skip_not_borrowable",
    "skip_short_price",
    SKIP_RESTRICTED_REASON,
)

#: `decisions.reason` of a plan full exit: a held name that left the targets.
LEFT_TARGETS_REASON = "left_targets"
#: `decisions.reason` of a plan full exit: a held name that left the universe.
LEFT_UNIVERSE_REASON = "left_universe"
#: `decisions.reason` (and `overrides.kind`) of an `exclude_name` override decision.
EXCLUDE_NAME_REASON = "exclude_name"
#: `decisions.reason` (and `overrides.kind`) of a `keep_name` override decision.
KEEP_NAME_REASON = "keep_name"
#: `overrides.kind` of an owner kill-switch engagement.
ENGAGE_KILL_SWITCH_KIND = "engage_kill_switch"
#: `overrides.kind` of an owner settlement of one order (`paper settle`, spec req
#: 17, #571): the only kind that carries a `client_order_id`.
SETTLE_ORDER_KIND = "settle_order"
#: `decisions.reason` of a forced exit of a delisted holding.
DELISTED_REASON = "delisted"
#: `decisions.reason` of a forced exit of a holding received but never targeted.
UNTARGETED_RECEIPT_REASON = "untargeted_receipt"
#: `decisions.reason` of a window stop's forced exit (also a `rebalance_events`
#: reason).
WINDOW_STOP_REASON = "window_stop"
#: Every `decisions.reason` the spec names (#377). A full exit is defined from
#: (decision, reason) and `plan` matches on these exact spellings, so the column is
#: a closed set.
DECISION_REASONS: tuple[str, ...] = (
    LEFT_TARGETS_REASON,
    LEFT_UNIVERSE_REASON,
    EXCLUDE_NAME_REASON,
    KEEP_NAME_REASON,
    DELISTED_REASON,
    UNTARGETED_RECEIPT_REASON,
    WINDOW_STOP_REASON,
    "skip_not_borrowable",
    "skip_short_price",
    "cover_delisted",
    "cover_drift",
    "cover_not_borrowable",
)

#: `reconciliations.status` of a reconciliation whose only residuals are
#: name-level breaks (version 37; #2266 amendment item 1). It ranks below
#: `fills_lagging` and above `ok`.
BREAKS_STATUS = "breaks"
#: `adjustments.kind` of the entry that adopts the broker's figure for an
#: immaterial break (#2266 amendment item 6) and of the owner's `paper true-up`
#: (item 9); version 37.
AUTO_TRUE_UP_KIND = "auto_true_up"
OWNER_TRUE_UP_KIND = "owner_true_up"
#: `reconcile_breaks.event` (#2266 amendment item 4), `opened` first. A break is
#: open after one of `OPEN_BREAK_EVENTS` and closed after one of
#: `CLOSING_BREAK_EVENTS`, read from its latest event in write order.
OPEN_BREAK_EVENTS: tuple[str, ...] = ("opened", "observed", "reopened")
CLOSING_BREAK_EVENTS: tuple[str, ...] = (
    "auto_accepted",
    "auto_explained",
    "resolved_by_broker",
    "trued_up",
)
BREAK_EVENTS: tuple[str, ...] = (
    "opened",
    "observed",
    "auto_accepted",
    "auto_explained",
    "resolved_by_broker",
    "trued_up",
    "reopened",
)
#: `reconcile_breaks.cause` (#2266 amendment item 14), computed once at detection.
BREAK_CAUSES: tuple[str, ...] = ("corporate_action", "broker_activity", "data", "unattributed")

#: Every journal column the spec enumerates as a closed set, with its allowed
#: values; the DDL turns each into a `CHECK`. Columns in `NULLABLE_JOURNAL_ENUMS`
#: may also be NULL: the spec lists `null` among their values, or the row can
#: lack the thing (a skip decision has no side, a non-session run no kind).
JOURNAL_ENUMS: dict[tuple[str, str], tuple[str, ...]] = {
    ("paper_window_stops", "state"): ("requested", "closed", "abandoned"),
    ("paper_runs", "kind"): ("rebalance", "catch_up", "mark", "stop"),
    ("paper_runs", "invoked_by"): ("scheduler", "tty"),
    ("paper_run_results", "status"): (
        "ok",
        "halted",
        "stale",
        "skipped_kill_switch",
        "crashed",
        "failed",
        "no_session",
    ),
    ("rebalance_events", "status"): ("executed", "missed"),
    ("rebalance_events", "reason"): (
        "catch_up_lapsed",
        "kill_switch",
        "limit_breach",
        "skip_cap",
        WINDOW_STOP_REASON,
    ),
    ("decisions", "side"): SIDES,
    ("decisions", "position_side"): POSITION_SIDES,
    ("decisions", "decision"): (
        "trade",
        "skip_below_minimum",
        "skip_untradable",
        "skip_below_one_share",
        "skip_delisted",
        "skip_zero",
        "dust",
        "override",
        "forced_exit",
        "skip_not_borrowable",
        "skip_short_price",
        SKIP_RESTRICTED_REASON,
    ),
    ("decisions", "reason"): DECISION_REASONS,
    ("decision_events", "status"): ("skipped", "written_off"),
    ("decision_events", "reason"): DECISION_EVENT_REASONS,
    ("orders", "phase"): ("sell", "buy", "exit"),
    ("orders", "side"): SIDES,
    ("orders", "position_side"): POSITION_SIDES,
    ("order_events", "status"): (
        "pending",
        "accepted",
        "replay",
        "cancel_requested",
        "cancel_noop",
        "cancel_failed",
        "filled",
        "expired",
        "rejected",
        "cancelled",
        "pending_unresolved",
    ),
    ("order_events", "reason"): ORDER_EVENT_REASONS,
    ("fills", "source"): ("broker_feed", "broker_status"),
    ("fill_cursors", "writer_kind"): ("run", "resume"),
    ("outcomes", "kind"): ("position_return", "realised_pnl", "not_executed"),
    ("adjustments", "kind"): (
        "corporate_action_cash",
        "dividend_cash",
        "spinoff_receipt",
        "carried_residue",
        "fee_cash",
        "cash_in_lieu",
        "merger_receipt",
        AUTO_TRUE_UP_KIND,
        OWNER_TRUE_UP_KIND,
    ),
    ("adjustments", "origin"): ("dust", "untradable"),
    ("reconciliations", "status"): (
        "ok",
        "mismatch",
        "pending_unresolved",
        "fills_lagging",
        BREAKS_STATUS,
    ),
    ("kill_switch", "state"): ("engaged", "released"),
    ("kill_switch", "source"): ("owner", "fault", "drawdown"),
    ("overrides", "kind"): (
        EXCLUDE_NAME_REASON,
        KEEP_NAME_REASON,
        ENGAGE_KILL_SWITCH_KIND,
        SETTLE_ORDER_KIND,
    ),
    ("positions_daily", "position_side"): POSITION_SIDES,
    ("lots", "position_side"): POSITION_SIDES,
    ("disposals", "position_side"): POSITION_SIDES,
    ("reconcile_breaks", "event"): BREAK_EVENTS,
    ("reconcile_breaks", "cause"): BREAK_CAUSES,
}

NULLABLE_JOURNAL_ENUMS: frozenset[tuple[str, str]] = frozenset(
    {
        ("rebalance_events", "reason"),
        ("decisions", "side"),
        ("paper_runs", "kind"),
        ("decision_events", "reason"),
        ("adjustments", "origin"),
        ("order_events", "reason"),
        ("decisions", "reason"),
        ("reconcile_breaks", "cause"),
    }
)


def _check(table: str, column: str) -> str:
    """The `CHECK` restricting `table.column` to its `JOURNAL_ENUMS` values (and
    NULL when it is in `NULLABLE_JOURNAL_ENUMS`)."""
    allowed = ", ".join(f"'{value}'" for value in JOURNAL_ENUMS[table, column])
    check = f"{column} IN ({allowed})"
    if (table, column) in NULLABLE_JOURNAL_ENUMS:
        return f"CHECK ({column} IS NULL OR {check})"
    return f"CHECK ({check})"


_CREATE_PAPER_WINDOWS = f"""
CREATE TABLE IF NOT EXISTS paper_windows (
    window_id BIGINT NOT NULL PRIMARY KEY,
    hypothesis_id BIGINT NOT NULL,
    first_rebalance_session DATE NOT NULL,
    account_id VARCHAR NOT NULL,
    starting_cash DOUBLE NOT NULL,
    starting_equity DOUBLE NOT NULL,
    code_version VARCHAR NOT NULL,
    started_at TIMESTAMPTZ NOT NULL,
    frozen_json VARCHAR NOT NULL,
    frozen_sha256 VARCHAR NOT NULL,
    book_id VARCHAR NOT NULL DEFAULT '{DEFAULT_BOOK_ID}',
    activities_seen_json VARCHAR,
    {_JOURNAL_TIMESTAMPS}
)
"""

# `abandoned` from the start (#247 Q13; T64b amends the spec to match).
_CREATE_PAPER_WINDOW_STOPS = f"""
CREATE TABLE IF NOT EXISTS paper_window_stops (
    window_id BIGINT NOT NULL,
    "at" TIMESTAMPTZ NOT NULL,
    state VARCHAR NOT NULL,
    reason VARCHAR,
    reconciliation_id BIGINT,
    residues_json VARCHAR,
    {_JOURNAL_TIMESTAMPS},
    {_check("paper_window_stops", "state")}
)
"""

# code_dirty is NULL outside a git checkout, as `trials.code_dirty`. On a
# non-session day the run has no S and no kind (it exits with a `no_session`
# result), so session and kind are NULL together.
_CREATE_PAPER_RUNS = f"""
CREATE TABLE IF NOT EXISTS paper_runs (
    run_id BIGINT NOT NULL PRIMARY KEY,
    window_id BIGINT NOT NULL,
    session DATE,
    kind VARCHAR,
    started_at TIMESTAMPTZ NOT NULL,
    invoked_by VARCHAR NOT NULL,
    code_version VARCHAR NOT NULL,
    code_dirty BOOLEAN,
    {_JOURNAL_TIMESTAMPS},
    {_check("paper_runs", "kind")},
    {_check("paper_runs", "invoked_by")},
    CHECK ((session IS NULL) = (kind IS NULL))
)
"""

# One result per run: a run's outcome is this row, never an update; a run
# without one is `unfinished`.
_CREATE_PAPER_RUN_RESULTS = f"""
CREATE TABLE IF NOT EXISTS paper_run_results (
    run_id BIGINT NOT NULL PRIMARY KEY,
    finished_at TIMESTAMPTZ NOT NULL,
    status VARCHAR NOT NULL,
    fault_type VARCHAR,
    message VARCHAR,
    clock_fault BOOLEAN NOT NULL,
    {_JOURNAL_TIMESTAMPS},
    {_check("paper_run_results", "status")}
)
"""

# One plan per planning run (a catch-up re-uses the decisions, never re-plans).
# store_max_ingested_at is NULL on a store with no fact rows, as in `trials`.
_CREATE_PAPER_PLANS = f"""
CREATE TABLE IF NOT EXISTS paper_plans (
    run_id BIGINT NOT NULL PRIMARY KEY,
    plan_trial_id BIGINT NOT NULL,
    rebalance_session DATE NOT NULL,
    store_max_ingested_at TIMESTAMPTZ,
    n_universe INTEGER NOT NULL,
    n_targets INTEGER NOT NULL,
    n_orders_below_min_at_live_capital INTEGER NOT NULL,
    {_JOURNAL_TIMESTAMPS}
)
"""

# `pending` is derived (F_i <= S and no row), never stored.
_CREATE_REBALANCE_EVENTS = f"""
CREATE TABLE IF NOT EXISTS rebalance_events (
    rebalance_session DATE NOT NULL,
    run_id BIGINT NOT NULL,
    status VARCHAR NOT NULL,
    reason VARCHAR,
    {_JOURNAL_TIMESTAMPS},
    {_check("rebalance_events", "status")},
    {_check("rebalance_events", "reason")}
)
"""

_CREATE_PAPER_REPORTS = f"""
CREATE TABLE IF NOT EXISTS paper_reports (
    window_id BIGINT NOT NULL,
    trial_id BIGINT NOT NULL,
    through_session DATE NOT NULL,
    run_at TIMESTAMPTZ NOT NULL,
    {_JOURNAL_TIMESTAMPS}
)
"""

#: `signals.reason`'s closed part (version 14, #1153, T127). Any other reason
#: is an exclusion, `EXCLUDED_REASON_PREFIX` plus a reason the family's signal
#: declares (`excluded_no_history` for `momentum`): the database enforces the
#: prefix only, and the paper planner checks the suffix against the family
#: (ADR 0014 point 3), so a new family's reason needs no `store/` edit. Not in
#: `JOURNAL_ENUMS`, which holds closed sets only.
SIGNAL_REASONS: tuple[str, ...] = ("selected", "below_cut")
EXCLUDED_REASON_PREFIX = "excluded_"

_SIGNAL_REASONS_SQL = ", ".join(f"'{reason}'" for reason in SIGNAL_REASONS)
_SIGNALS_REASON_CHECK = (
    f"CHECK (reason IN ({_SIGNAL_REASONS_SQL}) OR starts_with(reason, '{EXCLUDED_REASON_PREFIX}'))"
)

# score and rank are NULL for an excluded name.
_CREATE_SIGNALS = f"""
CREATE TABLE IF NOT EXISTS signals (
    run_id BIGINT NOT NULL,
    rebalance_session DATE NOT NULL,
    security_id VARCHAR NOT NULL,
    score DOUBLE,
    rank INTEGER,
    reason VARCHAR NOT NULL,
    {_JOURNAL_TIMESTAMPS},
    {_SIGNALS_REASON_CHECK}
)
"""

# rebalance_session is NULL for a decision outside a rebalance (a forced
# exit); side is NULL on a decision that trades nothing (a skip, dust).
# `reason` is a closed set since version 7 (#377).
# whole_share is the fractionable flag at decision time, read from this row
# and never from the live asset.
_CREATE_DECISIONS = f"""
CREATE TABLE IF NOT EXISTS decisions (
    decision_id BIGINT NOT NULL PRIMARY KEY,
    run_id BIGINT NOT NULL,
    rebalance_session DATE,
    security_id VARCHAR NOT NULL,
    target_weight DOUBLE,
    drifted_weight DOUBLE,
    side VARCHAR,
    planned_notional DOUBLE,
    planned_quantity DOUBLE,
    target_notional DOUBLE,
    whole_share BOOLEAN NOT NULL,
    decision VARCHAR NOT NULL,
    reason VARCHAR,
    override_id BIGINT,
    position_side VARCHAR NOT NULL DEFAULT '{LONG}',
    book_id VARCHAR NOT NULL DEFAULT '{DEFAULT_BOOK_ID}',
    {_JOURNAL_TIMESTAMPS},
    {_check("decisions", "side")},
    {_check("decisions", "position_side")},
    {_check("decisions", "decision")},
    {_check("decisions", "reason")}
)
"""

_CREATE_DECISION_EVENTS = f"""
CREATE TABLE IF NOT EXISTS decision_events (
    decision_id BIGINT NOT NULL,
    run_id BIGINT NOT NULL,
    status VARCHAR NOT NULL,
    reason VARCHAR,
    unfunded_notional DOUBLE,
    {_JOURNAL_TIMESTAMPS},
    {_check("decision_events", "status")},
    {_check("decision_events", "reason")}
)
"""

# An order is sized by notional or by quantity, so each may be NULL.
_CREATE_ORDERS = f"""
CREATE TABLE IF NOT EXISTS orders (
    client_order_id VARCHAR NOT NULL PRIMARY KEY,
    decision_id BIGINT NOT NULL,
    run_id BIGINT NOT NULL,
    session DATE NOT NULL,
    attempt INTEGER NOT NULL,
    phase VARCHAR NOT NULL,
    security_id VARCHAR NOT NULL,
    symbol VARCHAR NOT NULL,
    side VARCHAR NOT NULL,
    notional DOUBLE,
    quantity DOUBLE,
    position_side VARCHAR NOT NULL DEFAULT '{LONG}',
    order_type VARCHAR NOT NULL DEFAULT '{ORDER_SHAPE_DEFAULTS["order_type"]}',
    time_in_force VARCHAR NOT NULL DEFAULT '{ORDER_SHAPE_DEFAULTS["time_in_force"]}',
    limit_price DOUBLE,
    stop_price DOUBLE,
    asset_class VARCHAR NOT NULL DEFAULT '{ORDER_SHAPE_DEFAULTS["asset_class"]}',
    order_class VARCHAR NOT NULL DEFAULT '{ORDER_SHAPE_DEFAULTS["order_class"]}',
    multiplier DOUBLE NOT NULL DEFAULT {ORDER_SHAPE_DEFAULTS["multiplier"]},
    parent_order_id VARCHAR,
    book_id VARCHAR NOT NULL DEFAULT '{DEFAULT_BOOK_ID}',
    sells_in_flight_at_submit BOOLEAN NOT NULL,
    {_JOURNAL_TIMESTAMPS},
    {_check("orders", "phase")},
    {_check("orders", "side")},
    {_check("orders", "position_side")}
)
"""

# event_at is the broker's instant (NULL before the broker has one, e.g. a
# `pending` row written before submit); `reason` is a closed set since version 6.
_CREATE_ORDER_EVENTS = f"""
CREATE TABLE IF NOT EXISTS order_events (
    client_order_id VARCHAR NOT NULL,
    event_at TIMESTAMPTZ,
    status VARCHAR NOT NULL,
    reason VARCHAR,
    broker_order_id VARCHAR,
    filled_quantity DOUBLE,
    filled_avg_price DOUBLE,
    raw_json VARCHAR,
    {_JOURNAL_TIMESTAMPS},
    {_check("order_events", "status")},
    {_check("order_events", "reason")}
)
"""

# quantity is unsigned (side comes from the order). A `broker_status` row is
# the implied residual that completes an order (`broker_fill_id =
# synthetic:<client_order_id>`): its price is stored as computed and flagged
# price_implied, which is exactly `source = 'broker_status'`; only
# `broker_feed` rows must have a positive price. A
# later real fill supersedes it through superseded_by; every reader goes
# through `store.journal`'s accessor, which hides superseded rows.
_CREATE_FILLS = f"""
CREATE TABLE IF NOT EXISTS fills (
    fill_id BIGINT NOT NULL PRIMARY KEY,
    client_order_id VARCHAR NOT NULL,
    filled_at TIMESTAMPTZ NOT NULL,
    quantity DOUBLE NOT NULL,
    price DOUBLE NOT NULL,
    price_implied BOOLEAN NOT NULL,
    broker_fill_id VARCHAR NOT NULL UNIQUE,
    source VARCHAR NOT NULL,
    superseded_by BIGINT,
    {_JOURNAL_TIMESTAMPS},
    {_check("fills", "source")},
    CHECK (quantity > 0),
    CHECK (price_implied = (source = 'broker_status')),
    CHECK (source <> 'broker_feed' OR price > 0)
)
"""

_CREATE_FILL_CURSORS = f"""
CREATE TABLE IF NOT EXISTS fill_cursors (
    writer_kind VARCHAR NOT NULL,
    writer_id BIGINT NOT NULL,
    collected_through TIMESTAMPTZ NOT NULL,
    {_JOURNAL_TIMESTAMPS},
    {_check("fill_cursors", "writer_kind")}
)
"""

# Written first; the outcome is the `kill_switch` `released` row carrying
# this resume_id, or its absence.
_CREATE_RESUME_INVOCATIONS = f"""
CREATE TABLE IF NOT EXISTS resume_invocations (
    resume_id BIGINT NOT NULL PRIMARY KEY,
    "at" TIMESTAMPTZ NOT NULL,
    reason VARCHAR NOT NULL,
    accept_broker_fills BOOLEAN NOT NULL,
    accept_rejections BOOLEAN NOT NULL,
    book_id VARCHAR,
    {_JOURNAL_TIMESTAMPS}
)
"""

# One row per resume given `--accept-rejections` (#472) or accepting a fill-band
# fault with `--accept-fill-band` (#3130), written once its verdicts are judged and
# before its reconciliation and release: a JSON list of the rejection-cap verdicts
# the flag accepted (`[]` when there was none) and of the band faults accepted
# (entries with `"kind": "fill_band"`). It is
# not a release: that is the `kill_switch` `released` row citing the resume_id.
_CREATE_RESUME_ACCEPTANCES = f"""
CREATE TABLE IF NOT EXISTS resume_acceptances (
    resume_id BIGINT NOT NULL PRIMARY KEY,
    accepted_json VARCHAR NOT NULL,
    {_JOURNAL_TIMESTAMPS}
)
"""

_CREATE_OUTCOMES = f"""
CREATE TABLE IF NOT EXISTS outcomes (
    client_order_id VARCHAR NOT NULL,
    through_session DATE NOT NULL,
    kind VARCHAR NOT NULL,
    value DOUBLE,
    contribution DOUBLE,
    mark_price DOUBLE,
    {_JOURNAL_TIMESTAMPS},
    {_check("outcomes", "kind")}
)
"""

# A session with no position (cash only, as at close(T_0) or after a full
# exit) is one row with security_id NULL and quantity 0, so its equity (cash)
# is still marked.
_CREATE_POSITIONS_DAILY = f"""
CREATE TABLE IF NOT EXISTS positions_daily (
    run_id BIGINT NOT NULL,
    session DATE NOT NULL,
    security_id VARCHAR,
    quantity DOUBLE NOT NULL,
    mark_price DOUBLE,
    value DOUBLE,
    cash DOUBLE,
    tradable BOOLEAN,
    position_side VARCHAR NOT NULL DEFAULT '{LONG}',
    book_id VARCHAR NOT NULL DEFAULT '{DEFAULT_BOOK_ID}',
    {_JOURNAL_TIMESTAMPS},
    {_check("positions_daily", "position_side")},
    CHECK (security_id IS NOT NULL OR quantity = 0)
)
"""

_CREATE_ADJUSTMENTS = f"""
CREATE TABLE IF NOT EXISTS adjustments (
    adjustment_id BIGINT NOT NULL PRIMARY KEY,
    window_id BIGINT NOT NULL,
    run_id BIGINT,
    session DATE NOT NULL,
    kind VARCHAR NOT NULL,
    origin VARCHAR,
    security_id VARCHAR,
    quantity DOUBLE,
    cash DOUBLE,
    explanation_json VARCHAR,
    book_id VARCHAR NOT NULL DEFAULT '{DEFAULT_BOOK_ID}',
    broker_activity_id VARCHAR UNIQUE,
    {_JOURNAL_TIMESTAMPS},
    {_check("adjustments", "kind")},
    {_check("adjustments", "origin")}
)
"""

_CREATE_RECONCILIATIONS = f"""
CREATE TABLE IF NOT EXISTS reconciliations (
    reconciliation_id BIGINT NOT NULL PRIMARY KEY,
    window_id BIGINT NOT NULL,
    run_id BIGINT,
    "at" TIMESTAMPTZ NOT NULL,
    status VARCHAR NOT NULL,
    broker_cash DOUBLE,
    mismatches_json VARCHAR,
    book_id VARCHAR NOT NULL DEFAULT '{DEFAULT_BOOK_ID}',
    {_JOURNAL_TIMESTAMPS},
    {_check("reconciliations", "status")}
)
"""

_CREATE_KILL_SWITCH = f"""
CREATE TABLE IF NOT EXISTS kill_switch (
    event_id BIGINT NOT NULL PRIMARY KEY,
    window_id BIGINT NOT NULL,
    "at" TIMESTAMPTZ NOT NULL,
    state VARCHAR NOT NULL,
    source VARCHAR NOT NULL,
    fault_type VARCHAR,
    reason VARCHAR,
    run_id BIGINT,
    override_id BIGINT,
    resume_id BIGINT,
    reconciliation_id BIGINT,
    peak_equity DOUBLE,
    {_JOURNAL_TIMESTAMPS},
    {_check("kill_switch", "state")},
    {_check("kill_switch", "source")}
)
"""

# The frozen `paper.min_override_reason_chars` is checked by the writer; the
# schema refuses a blank reason whatever the config says.
_CREATE_OVERRIDES = f"""
CREATE TABLE IF NOT EXISTS overrides (
    override_id BIGINT NOT NULL PRIMARY KEY,
    window_id BIGINT NOT NULL,
    made_at TIMESTAMPTZ NOT NULL,
    rebalance_session DATE,
    security_id VARCHAR,
    client_order_id VARCHAR,
    kind VARCHAR NOT NULL,
    reason VARCHAR NOT NULL,
    {_JOURNAL_TIMESTAMPS},
    {_check("overrides", "kind")},
    CHECK (length(trim(reason)) >= 1),
    CHECK ((kind = '{SETTLE_ORDER_KIND}') = (client_order_id IS NOT NULL))
)
"""

# run_id is NULL for an alert raised outside a run (`locked`, `no_window`).
# session is the run's S, or the calendar session containing `at` (the next
# one on a non-session day): always set, since alerts dedupe on it. book_id
# (version 19, ADR 0017 B.6): the book whose run or entry raised it, so the
# session-scoped kinds dedupe per (book, kind, session).
_CREATE_ALERTS = f"""
CREATE TABLE IF NOT EXISTS alerts (
    alert_id BIGINT NOT NULL PRIMARY KEY,
    run_id BIGINT,
    session DATE NOT NULL,
    kind VARCHAR NOT NULL,
    message VARCHAR NOT NULL,
    "at" TIMESTAMPTZ NOT NULL,
    book_id VARCHAR NOT NULL DEFAULT '{DEFAULT_BOOK_ID}',
    {_JOURNAL_TIMESTAMPS}
)
"""

_CREATE_ALERT_DELIVERIES = f"""
CREATE TABLE IF NOT EXISTS alert_deliveries (
    alert_id BIGINT NOT NULL,
    channel VARCHAR NOT NULL,
    "at" TIMESTAMPTZ NOT NULL,
    ok BOOLEAN NOT NULL,
    error VARCHAR,
    {_JOURNAL_TIMESTAMPS}
)
"""

# cusip is NULL when the broker's asset has none; fill_id is NULL for a lot
# merged from an order's fills at its average price (a `price_implied` fill).
_CREATE_LOTS = f"""
CREATE TABLE IF NOT EXISTS lots (
    lot_id BIGINT NOT NULL PRIMARY KEY,
    account_id VARCHAR NOT NULL,
    account_type VARCHAR NOT NULL,
    account_owner VARCHAR NOT NULL,
    security_id VARCHAR NOT NULL,
    symbol VARCHAR NOT NULL,
    cusip VARCHAR,
    trade_at TIMESTAMPTZ NOT NULL,
    trade_date_local DATE NOT NULL,
    quantity DOUBLE NOT NULL,
    cost_basis DOUBLE NOT NULL,
    fill_id BIGINT,
    position_side VARCHAR NOT NULL DEFAULT '{LONG}',
    book_id VARCHAR NOT NULL DEFAULT '{DEFAULT_BOOK_ID}',
    {_JOURNAL_TIMESTAMPS},
    {_check("lots", "position_side")}
)
"""

_CREATE_DISPOSALS = f"""
CREATE TABLE IF NOT EXISTS disposals (
    disposal_id BIGINT NOT NULL PRIMARY KEY,
    lot_id BIGINT NOT NULL,
    account_id VARCHAR NOT NULL,
    trade_at TIMESTAMPTZ NOT NULL,
    trade_date_local DATE NOT NULL,
    quantity DOUBLE NOT NULL,
    proceeds DOUBLE NOT NULL,
    realised_pnl DOUBLE NOT NULL,
    tax_year INTEGER NOT NULL,
    fill_id BIGINT,
    position_side VARCHAR NOT NULL DEFAULT '{LONG}',
    book_id VARCHAR NOT NULL DEFAULT '{DEFAULT_BOOK_ID}',
    {_JOURNAL_TIMESTAMPS},
    {_check("disposals", "position_side")}
)
"""

_CREATE_WASH_SALE_FLAGS = f"""
CREATE TABLE IF NOT EXISTS wash_sale_flags (
    flag_id BIGINT NOT NULL PRIMARY KEY,
    disposal_id BIGINT NOT NULL,
    replacement_lot_id BIGINT NOT NULL,
    matched_quantity DOUBLE NOT NULL,
    disallowed_amount DOUBLE NOT NULL,
    scanned_at TIMESTAMPTZ NOT NULL,
    {_JOURNAL_TIMESTAMPS}
)
"""

# Version 37 (#2266 amendment item 4, plan T280a): one row per break event,
# append-only. `event_id` is write order; a break's state is its latest event's
# (`OPEN_BREAK_EVENTS` or `CLOSING_BREAK_EVENTS`). The name is `security_id`, or
# the broker `symbol` for `unknown_symbol`, so one of them is set. `dollar_size`
# is NULL for an unpriced break, which is always material. An `opened` event
# comes from a reconciliation and carries its cause; `trued_up` and `reopened`
# carry the owner's non-blank reason. `store.journal.append` holds the event
# order and the one-open-break-per-(window, name) rule, which a `CHECK` cannot.
_OWNER_BREAK_EVENTS = "'trued_up', 'reopened'"
_CREATE_RECONCILE_BREAKS = f"""
CREATE TABLE IF NOT EXISTS reconcile_breaks (
    event_id BIGINT NOT NULL PRIMARY KEY,
    break_id VARCHAR NOT NULL,
    window_id BIGINT NOT NULL,
    book_id VARCHAR NOT NULL,
    event VARCHAR NOT NULL,
    parts_json VARCHAR NOT NULL,
    cause VARCHAR,
    security_id VARCHAR,
    symbol VARCHAR,
    ledger_quantity DOUBLE,
    broker_quantity DOUBLE,
    cash_amount DOUBLE,
    reference_price DOUBLE,
    dollar_size DOUBLE,
    material BOOLEAN NOT NULL,
    first_seen_session DATE NOT NULL,
    reconciliation_id BIGINT,
    adjustment_ids_json VARCHAR,
    reason VARCHAR,
    {_JOURNAL_TIMESTAMPS},
    {_check("reconcile_breaks", "event")},
    {_check("reconcile_breaks", "cause")},
    CHECK (security_id IS NOT NULL OR symbol IS NOT NULL),
    CHECK (dollar_size IS NULL OR (isfinite(dollar_size) AND dollar_size >= 0)),
    CHECK (dollar_size IS NOT NULL OR material),
    CHECK (event <> 'opened' OR (cause IS NOT NULL AND reconciliation_id IS NOT NULL)),
    CHECK (event NOT IN ({_OWNER_BREAK_EVENTS}) OR regexp_matches(coalesce(reason, ''), '\\S'))
)
"""

#: The paper-trading journal tables added at schema version 5, disjoint
#: from `TABLE_NAMES` and `REGISTRY_TABLE_NAMES`, so the look-ahead harness
#: never sees them.
JOURNAL_TABLE_NAMES: tuple[str, ...] = (
    "paper_windows",
    "paper_window_stops",
    "paper_runs",
    "paper_run_results",
    "paper_plans",
    "rebalance_events",
    "paper_reports",
    "signals",
    "decisions",
    "decision_events",
    "orders",
    "order_events",
    "fills",
    "fill_cursors",
    "resume_invocations",
    "resume_acceptances",
    "outcomes",
    "positions_daily",
    "adjustments",
    "reconciliations",
    "kill_switch",
    "overrides",
    "alerts",
    "alert_deliveries",
    "lots",
    "disposals",
    "wash_sale_flags",
    "reconcile_breaks",
)

#: Journal tables added after version 5 (#472; `reconcile_breaks` at 37), which a
#: read-only connection to an older journal store lacks:
#: `store.journal.require_journal` does not ask for them, so every other journal
#: read keeps working there.
LATER_JOURNAL_TABLE_NAMES: tuple[str, ...] = ("resume_acceptances", "reconcile_breaks")

_JOURNAL_TABLE_DDL: tuple[str, ...] = (
    _CREATE_PAPER_WINDOWS,
    _CREATE_PAPER_WINDOW_STOPS,
    _CREATE_PAPER_RUNS,
    _CREATE_PAPER_RUN_RESULTS,
    _CREATE_PAPER_PLANS,
    _CREATE_REBALANCE_EVENTS,
    _CREATE_PAPER_REPORTS,
    _CREATE_SIGNALS,
    _CREATE_DECISIONS,
    _CREATE_DECISION_EVENTS,
    _CREATE_ORDERS,
    _CREATE_ORDER_EVENTS,
    _CREATE_FILLS,
    _CREATE_FILL_CURSORS,
    _CREATE_RESUME_INVOCATIONS,
    _CREATE_RESUME_ACCEPTANCES,
    _CREATE_OUTCOMES,
    _CREATE_POSITIONS_DAILY,
    _CREATE_ADJUSTMENTS,
    _CREATE_RECONCILIATIONS,
    _CREATE_KILL_SWITCH,
    _CREATE_OVERRIDES,
    _CREATE_ALERTS,
    _CREATE_ALERT_DELIVERIES,
    _CREATE_LOTS,
    _CREATE_DISPOSALS,
    _CREATE_WASH_SALE_FLAGS,
)

#: Version 37's journal table (#2266, T280a), created by `init_schema`'s DDL pass
#: on every writable store; kept out of `_JOURNAL_TABLE_DDL`, as `_MERGERS_TABLE_DDL`
#: is out of `_TABLE_DDL`, so the pinned DDL of earlier versions does not move.
_BREAKS_TABLE_DDL: tuple[str, ...] = (_CREATE_RECONCILE_BREAKS,)


# Research-experiment registry (schema version 12; research-registry spec req 1
# and "Data / interfaces" > Tables, plan T80). Not fact tables: every row
# carries `known_at` (`db.utc_now()` at the write, tz-aware UTC, NOT NULL) and
# none of the other three common columns, and the tables stay out of
# `TABLE_NAMES` so the look-ahead harness never sees them. Append-only by
# contract (`store.research`, T81, exposes inserts and reads only); a run's
# outcome is its one `research_results` row (the primary key), never an update
# of `research_runs`. No foreign keys and no sequences, as for the trial
# registry: ids are `MAX + 1` inside the write transaction. Every JSON payload
# is VARCHAR (no json extension, `configure_connection`). The schema-level
# backstops are the primary keys, a `CHECK` on every column the spec
# enumerates (each set a code constant below, pinned by a test: a new value is
# a spec amendment), `verdict` and a positive `n_configurations` set on an `ok`
# result (req 8, req 9), and the two req 2 rules N depends on (`return` implies
# `touches_returns` implies a `family`). The other req 2 and req 11 refusals
# belong to the parser and `store.research`: a refused registration or dataset
# never reaches these tables.

#: `research_registrations.kind` (spec "Definitions", Kind).
RESEARCH_KINDS: tuple[str, ...] = ("agreement", "benchmark", "robustness", "economic", "return")

#: `research_registrations.stage`: the brief §2 gates 2 to 7 (stage 1 has no runs).
RESEARCH_STAGES: tuple[int, ...] = (2, 3, 4, 5, 6, 7)

#: `research_registrations.provenance` (spec "Definitions", Provenance).
RESEARCH_PROVENANCES: tuple[str, ...] = (
    "human",
    "deterministic",
    "classical",
    "model_historical",
    "model_prospective",
    "pit_model",
)

#: `research_registrations.primary_direction`.
RESEARCH_DIRECTIONS: tuple[str, ...] = ("greater", "less")

#: `research_registrations.multiplicity_method`.
RESEARCH_MULTIPLICITY_METHODS: tuple[str, ...] = ("holm", "fixed_sequence", "bh", "none")

#: `research_runs.split` (spec "Definitions", Split).
RESEARCH_SPLITS: tuple[str, ...] = ("dev", "cal", "test", "prospective", "pilot", "full", "none")

#: `research_runs.confirmatory_basis` (req 7); `none` on an exploratory run.
RESEARCH_CONFIRMATORY_BASES: tuple[str, ...] = ("predates_dataset", "sealed_split", "none")

#: `research_results.outcome` (req 8).
RESEARCH_OUTCOMES: tuple[str, ...] = (
    "ok",
    "failed",
    "refused_window",
    "refused_holdout",
    "refused_split",
    "refused_budget",
    "abandoned",
)

#: `research_results.verdict` (req 8), set exactly on an `ok` result;
#: `not_computable` (version 41, #2617) for a NaN or infinite primary.
RESEARCH_VERDICTS: tuple[str, ...] = ("pass", "fail", "underpowered", "n/a", "not_computable")

#: `research_decisions.kind` (req 2's `budget_amend`, req 5's `holdout_spend`;
#: the earlier draft's `import` was dropped with req 12, #810).
#: `verdict_relabel` (version 41, #2660) is written only by `_migrate_not_computable`.
RESEARCH_DECISION_KINDS: tuple[str, ...] = ("holdout_spend", "budget_amend", "verdict_relabel")

#: Every enumerated research column and its allowed values, one `CHECK` each
#: (`stage`, an integer, has its own `CHECK` over `RESEARCH_STAGES`).
RESEARCH_ENUMS: dict[tuple[str, str], tuple[str, ...]] = {
    ("research_registrations", "kind"): RESEARCH_KINDS,
    ("research_registrations", "provenance"): RESEARCH_PROVENANCES,
    ("research_registrations", "primary_direction"): RESEARCH_DIRECTIONS,
    ("research_registrations", "multiplicity_method"): RESEARCH_MULTIPLICITY_METHODS,
    ("research_runs", "split"): RESEARCH_SPLITS,
    ("research_runs", "confirmatory_basis"): RESEARCH_CONFIRMATORY_BASES,
    ("research_results", "outcome"): RESEARCH_OUTCOMES,
    ("research_results", "verdict"): RESEARCH_VERDICTS,
    ("research_decisions", "kind"): RESEARCH_DECISION_KINDS,
}


def _research_check(table: str, column: str, *, nullable: bool = False) -> str:
    """The `CHECK` restricting `table.column` to its `RESEARCH_ENUMS` values
    (and NULL when `nullable`)."""
    allowed = ", ".join(f"'{value}'" for value in RESEARCH_ENUMS[table, column])
    check = f"{column} IN ({allowed})"
    return f"CHECK ({column} IS NULL OR {check})" if nullable else f"CHECK ({check})"


_RESEARCH_STAGE_CHECK = f"CHECK (stage IN ({', '.join(str(s) for s in RESEARCH_STAGES)}))"

# One row per registration; an amendment is a new row pointing at the one it
# supersedes (`amends_registration_id`, NULL on the first of a chain). Two of
# req 2's refusals are backstopped here too, since N reads them: a `return`
# registration touches returns, and one that touches returns names a family. `family`
# is NULL unless the file names one (required when `touches_returns`, req 2);
# `hypothesis_ref`, `dataset_sha256_pin`, `primary_threshold` and the
# multiplicity family's id and size are optional in the file (req 2).
_CREATE_RESEARCH_REGISTRATIONS = f"""
CREATE TABLE IF NOT EXISTS research_registrations (
    registration_id BIGINT NOT NULL PRIMARY KEY,
    slug VARCHAR NOT NULL,
    kind VARCHAR NOT NULL,
    stage INTEGER NOT NULL,
    title VARCHAR NOT NULL,
    confirmatory BOOLEAN NOT NULL,
    provenance VARCHAR NOT NULL,
    touches_returns BOOLEAN NOT NULL,
    family VARCHAR,
    claims_json VARCHAR NOT NULL,
    hypothesis_ref VARCHAR,
    dataset_name VARCHAR NOT NULL,
    dataset_sha256_pin VARCHAR,
    window_start DATE NOT NULL,
    window_end DATE NOT NULL,
    splits_json VARCHAR NOT NULL,
    primary_metric VARCHAR NOT NULL,
    primary_direction VARCHAR NOT NULL,
    primary_threshold DOUBLE,
    primary_ci_level DOUBLE NOT NULL,
    primary_min_clusters INTEGER NOT NULL,
    primary_inference VARCHAR NOT NULL,
    secondary_json VARCHAR NOT NULL,
    comparison_set VARCHAR NOT NULL,
    multiplicity_method VARCHAR NOT NULL,
    multiplicity_family_id VARCHAR,
    multiplicity_family_size INTEGER,
    budget_runs INTEGER NOT NULL,
    budget_configurations INTEGER NOT NULL,
    stop_rule VARCHAR NOT NULL,
    expected_effect VARCHAR NOT NULL,
    seed BIGINT NOT NULL,
    doc_path VARCHAR NOT NULL,
    doc_sha256 VARCHAR NOT NULL,
    params_json VARCHAR NOT NULL,
    params_sha256 VARCHAR NOT NULL,
    amends_registration_id BIGINT,
    registered_by VARCHAR NOT NULL,
    known_at TIMESTAMPTZ NOT NULL,
    {_research_check("research_registrations", "kind")},
    {_RESEARCH_STAGE_CHECK},
    {_research_check("research_registrations", "provenance")},
    {_research_check("research_registrations", "primary_direction")},
    {_research_check("research_registrations", "multiplicity_method")},
    CHECK (kind <> 'return' OR touches_returns),
    CHECK (NOT touches_returns OR family IS NOT NULL)
)
"""

# One row per dataset version (req 11). `n_rows` is NULL for a non-tabular
# (directory) export; `event_column`, `split_path`, `split_sha256` and `seed`
# are NULL when not given; `split_spans_json` always holds the per-split event
# spans (`full` alone without a split file). `code_dirty` is NULL when
# `code_version` is 'unknown', as in `trials`.
_CREATE_RESEARCH_DATASETS = """
CREATE TABLE IF NOT EXISTS research_datasets (
    dataset_id BIGINT NOT NULL PRIMARY KEY,
    name VARCHAR NOT NULL,
    version VARCHAR NOT NULL,
    path VARCHAR NOT NULL,
    sha256 VARCHAR NOT NULL,
    n_rows BIGINT,
    event_start DATE NOT NULL,
    event_end DATE NOT NULL,
    event_column VARCHAR,
    split_path VARCHAR,
    split_sha256 VARCHAR,
    split_spans_json VARCHAR NOT NULL,
    sealed_splits_json VARCHAR NOT NULL,
    sealed_periods_json VARCHAR NOT NULL,
    locked BOOLEAN NOT NULL,
    seed BIGINT,
    code_version VARCHAR NOT NULL,
    code_dirty BOOLEAN,
    note VARCHAR,
    known_at TIMESTAMPTZ NOT NULL
)
"""

# One row per run, written at open and never updated (req 3); a refusal at
# open is a run row too, its outcome the result row. `store_max_ingested_at`
# is NULL for a run that reads no runtime-store data (or an empty store);
# `holdout_reason` is NULL unless `holdout_spent`. At least one configuration
# is declared (req 6, `--configurations` default 1).
_CREATE_RESEARCH_RUNS = f"""
CREATE TABLE IF NOT EXISTS research_runs (
    run_id BIGINT NOT NULL PRIMARY KEY,
    registration_id BIGINT NOT NULL,
    dataset_id BIGINT NOT NULL,
    dataset_sha256 VARCHAR NOT NULL,
    split VARCHAR NOT NULL,
    config_json VARCHAR NOT NULL,
    config_sha256 VARCHAR NOT NULL,
    n_configurations_declared INTEGER NOT NULL,
    confirmatory BOOLEAN NOT NULL,
    confirmatory_basis VARCHAR NOT NULL,
    code_version VARCHAR NOT NULL,
    code_dirty BOOLEAN,
    store_max_ingested_at TIMESTAMPTZ,
    synthetic BOOLEAN NOT NULL,
    holdout_spent BOOLEAN NOT NULL,
    holdout_repeat BOOLEAN NOT NULL,
    holdout_reason VARCHAR,
    run_by VARCHAR NOT NULL,
    note VARCHAR,
    known_at TIMESTAMPTZ NOT NULL,
    {_research_check("research_runs", "split")},
    {_research_check("research_runs", "confirmatory_basis")},
    CHECK (n_configurations_declared >= 1)
)
"""

# One row per run, the primary key, so a second result for a run raises
# (req 8). The statistics are NULL unless `ok` (a `failed` row from
# `write_result` keeps `n_configurations`, #1408); `verdict` is set exactly on an
# `ok` row, computed by code from the interval, and an `ok` row reports at least
# one evaluated configuration (`family_run_count` adds `ok` and `failed` runs to
# N, req 9 as amended by #1408).
_CREATE_RESEARCH_RESULTS = f"""
CREATE TABLE IF NOT EXISTS research_results (
    run_id BIGINT NOT NULL PRIMARY KEY,
    outcome VARCHAR NOT NULL,
    message VARCHAR,
    primary_value DOUBLE,
    primary_ci_low DOUBLE,
    primary_ci_high DOUBLE,
    n_observations BIGINT,
    n_clusters BIGINT,
    n_configurations INTEGER,
    secondary_json VARCHAR,
    exploratory_json VARCHAR,
    verdict VARCHAR,
    artifact_sha256 VARCHAR,
    artifact_path VARCHAR,
    known_at TIMESTAMPTZ NOT NULL,
    {_research_check("research_results", "outcome")},
    {_research_check("research_results", "verdict", nullable=True)},
    CHECK ((outcome = 'ok') = (verdict IS NOT NULL)),
    CHECK (outcome <> 'ok' OR (n_configurations IS NOT NULL AND n_configurations >= 1))
)
"""

# `registration_id` and `run_id` are NULL where the decision has none (a
# `budget_amend` names a registration, a `holdout_spend` a run).
_CREATE_RESEARCH_DECISIONS = f"""
CREATE TABLE IF NOT EXISTS research_decisions (
    decision_id BIGINT NOT NULL PRIMARY KEY,
    kind VARCHAR NOT NULL,
    registration_id BIGINT,
    run_id BIGINT,
    values_json VARCHAR NOT NULL,
    reason VARCHAR NOT NULL,
    made_by VARCHAR NOT NULL,
    known_at TIMESTAMPTZ NOT NULL,
    {_research_check("research_decisions", "kind")}
)
"""

# One row per launch that reached a return read outside a trial or run.
_CREATE_RESEARCH_EXPOSURES = """
CREATE TABLE IF NOT EXISTS research_exposures (
    exposure_id BIGINT NOT NULL PRIMARY KEY,
    candidate_ref VARCHAR NOT NULL,
    source VARCHAR NOT NULL,
    family VARCHAR,
    kill_line_url VARCHAR NOT NULL,
    kill_line_sha256 VARCHAR NOT NULL,
    kill_line_posted_at TIMESTAMPTZ NOT NULL,
    kill_line_basis VARCHAR NOT NULL,
    probe_path VARCHAR,
    probe_sha256 VARCHAR,
    probe_verified BOOLEAN NOT NULL,
    read_at TIMESTAMPTZ NOT NULL,
    window_start DATE NOT NULL,
    window_end DATE NOT NULL,
    data_pin_json VARCHAR NOT NULL,
    n_configurations INTEGER NOT NULL,
    verdict VARCHAR NOT NULL,
    desk_read_path VARCHAR NOT NULL,
    audit_url VARCHAR,
    overlaps_holdout BOOLEAN NOT NULL,
    holdout_reason VARCHAR,
    post_boundary BOOLEAN NOT NULL,
    synthetic BOOLEAN NOT NULL,
    recorded_by VARCHAR NOT NULL,
    code_version VARCHAR NOT NULL,
    code_dirty BOOLEAN,
    note VARCHAR,
    known_at TIMESTAMPTZ NOT NULL,
    CHECK (source IN ('store', 'open_data')),
    CHECK (verdict IN ('pass', 'fail', 'insufficient', 'incomplete')),
    CHECK (kill_line_basis IN ('posted_before_read', 'posted_after_read')),
    CHECK (probe_verified OR source = 'open_data'),
    CHECK (probe_sha256 IS NOT NULL OR NOT probe_verified),
    CHECK (n_configurations >= 1)
)
"""

_CREATE_RESEARCH_EXPOSURES_UNIQUE = """
CREATE UNIQUE INDEX IF NOT EXISTS research_exposures_launch_unique
ON research_exposures (candidate_ref, COALESCE(probe_sha256, ''), read_at)
"""

#: The research-registry tables added at schema version 12, disjoint from
#: `TABLE_NAMES` (the look-ahead harness never sees them), `REGISTRY_TABLE_NAMES`
#: and `JOURNAL_TABLE_NAMES`.
RESEARCH_TABLE_NAMES: tuple[str, ...] = (
    "research_registrations",
    "research_datasets",
    "research_runs",
    "research_results",
    "research_decisions",
    "research_exposures",
)

_RESEARCH_TABLE_DDL: tuple[str, ...] = (
    _CREATE_RESEARCH_REGISTRATIONS,
    _CREATE_RESEARCH_DATASETS,
    _CREATE_RESEARCH_RUNS,
    _CREATE_RESEARCH_RESULTS,
    _CREATE_RESEARCH_DECISIONS,
    _CREATE_RESEARCH_EXPOSURES,
    _CREATE_RESEARCH_EXPOSURES_UNIQUE,
)

#: The column version 12 adds to `trial_results` (req 9): the research share of
#: a backtest's N, NULL on every row written before the migration. Added by
#: `ALTER TABLE` after the DDL pass (`_migrate_n_research`), so the pinned
#: `_REGISTRY_TABLE_DDL` never changes.
N_RESEARCH_COLUMN = "n_research"

#: Nullable share of backtest N from desk-read exposures (version 44, T355).
N_EXPOSURE_COLUMN = "n_exposure"

#: The six columns version 13 adds to `trial_rebalances` (#720, #1033, T85d):
#: the `profitability` family's per-rebalance ranking and exclusion counts,
#: NULL on every row written before the migration and on every `momentum`
#: row (that family never reads `statement_facts` or `sics`, so it never has
#: these counts). Added by `ALTER TABLE` after the DDL pass
#: (`_migrate_profitability_rebalance_counts`), so the pinned
#: `_REGISTRY_TABLE_DDL` never changes.
PROFITABILITY_REBALANCE_COLUMNS: tuple[str, ...] = (
    "n_ranked",
    "n_excluded_no_facts",
    "n_excluded_stale_facts",
    "n_excluded_sector",
    "n_excluded_malformed",
    "n_derived",
)

#: Every fixed `trial_rebalances` count column (version 14, #1153, T127): each
#: is written from the rebalance's counts by name, NULL when the family does
#: not report it, and the version-14 migration copies each non-NULL value into
#: `trial_rebalance_counts` under the column's name.
REBALANCE_COUNT_COLUMNS: tuple[str, ...] = (
    "n_excluded_no_history",
    *PROFITABILITY_REBALANCE_COLUMNS,
)


def require_research(conn: duckdb.DuckDBPyConnection) -> None:
    """Require the registry tables used by existing research readers.

    `research_exposures` is excluded, and no version is read: a read-only store
    from before the exposure migration still serves those readers (the
    review module's no-runtime-table test pins that `require_research` reads
    nothing but table metadata); exposure-specific readers check their own
    table.
    """
    names = tuple(n for n in RESEARCH_TABLE_NAMES if n != "research_exposures")
    (present,) = conn.execute(  # type: ignore[misc]
        "SELECT COUNT(*) FROM duckdb_tables() WHERE database_name = current_database() "
        "AND schema_name = current_schema() AND table_name IN "
        f"({', '.join('?' for _ in names)})",
        list(names),
    ).fetchone()
    if present != len(names):
        raise ResearchNotInitialised(
            "research registry not initialised (a research table is missing); "
            "any writing command migrates the store to the current version"
        )


def _is_read_only(conn: duckdb.DuckDBPyConnection) -> bool:
    """Whether `conn`'s current database is attached read-only."""
    result = conn.execute(
        "SELECT readonly FROM duckdb_databases() WHERE database_name = current_database()"
    ).fetchone()
    return bool(result[0]) if result is not None else False


def _max_version(conn: duckdb.DuckDBPyConnection) -> int | None:
    """The highest recorded schema version, or None if there is none (no
    `schema_version` table, or an empty one)."""
    exists = conn.execute(
        "SELECT COUNT(*) FROM duckdb_tables() "
        "WHERE database_name = current_database() AND schema_name = current_schema() "
        "AND table_name = 'schema_version'"
    ).fetchone()
    if exists is None or exists[0] == 0:
        return None
    result = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return result[0] if result is not None else None


def stored_version(conn: duckdb.DuckDBPyConnection) -> int | None:
    """Return the store's highest recorded schema version, if any."""
    return _max_version(conn)


def _check_read_only(conn: duckdb.DuckDBPyConnection) -> None:
    """The read-only path of `init_schema`: no DDL, only a version check."""
    max_version = _max_version(conn)
    if max_version in (
        _PRE_JOURNAL_VERSION,
        _PRE_ORDER_EVENT_REASON_VERSION,
        _PRE_DECISION_REASON_VERSION,
        _PRE_ACCEPT_REJECTIONS_VERSION,
        _PRE_SETTLE_ORDER_VERSION,
        _PRE_STATEMENT_FACTS_VERSION,
        _PRE_RETRACTION_VERSION,
        _PRE_RESEARCH_VERSION,
        _PRE_PROFITABILITY_VERSION,
        _PRE_REBALANCE_COUNTS_VERSION,
        _PRE_PERIOD_KEYS_VERSION,
        _PRE_LAB_VERSION,
        _PRE_EXPANSION_SEAMS_VERSION,
        _PRE_RELEASE_VERSION,
        _PRE_ALERT_BOOKS_VERSION,
        _PRE_SHAKEDOWN_VERSION,
        _PRE_FILING_EVENTS_VERSION,
        _PRE_OPERATIONS_BOOK_VERSION,
        _PRE_RATES_VERSION,
        _PRE_BORROW_STATUS_VERSION,
        _PRE_FILING_NAME_VERSION,
        _PRE_FEE_ACTIVITIES_VERSION,
        _PRE_CASH_IN_LIEU_VERSION,
        _PRE_SYMBOL_CHANGES_VERSION,
        _PRE_SKIP_REASONS_VERSION,
        _PRE_OPENFIGI_TYPES_VERSION,
        _PRE_SUCCESSOR_CHAINS_VERSION,
        _PRE_PENDING_UNRESOLVED_VERSION,
        _PRE_COST_LEVEL_KIND_VERSION,
        _PRE_SHORT_REASONS_VERSION,
        _PRE_MERGERS_VERSION,
        _PRE_MERGER_RECEIPT_VERSION,
        _PRE_BREAKS_VERSION,
        _PRE_ASSETS_INTERSECTION_VERSION,
        _PRE_SPINOFF_ALLOCATIONS_VERSION,
        _PRE_SEC_FORMS_VERSION,
        _PRE_NOT_COMPUTABLE_VERSION,
        _PRE_SNAPSHOT_SIGHTINGS_VERSION,
        _PRE_DELISTING_REASONS_VERSION,
        _PRE_RESEARCH_EXPOSURES_VERSION,
        _PRE_FILING_INDEX_VERSION,
        _PRE_LIST_POSITION_VERSION,
        _PRE_RESUME_BOOK_VERSION,
        _PRE_ISSUER_CLASS_VERSION,
        _PRE_RETRACTED_ROWS_VERSION,
        _PRE_RETRACTED_MASTER_VERSION,
        _PRE_UNDERIVED_CHECKS_VERSION,
        _PRE_WORK_UNITS_VERSION,
        CURRENT_SCHEMA_VERSION,
    ):
        # Version 4 serves fact and registry reads; versions 5 to 8 every journal
        # read but `overrides` (no `client_order_id` before 9), and versions 5 to 7
        # none of `resume_invocations` and `resume_acceptances` either; version 9
        # every read but `statement_facts`; version 10 every read (no
        # `retracted` column: no retraction, see `has_retracted`); version 11
        # every read but the research tables (`require_research` raises
        # `ResearchNotInitialised`) and `trial_results.n_research`; version 12
        # every read but `trial_rebalances`'s six `PROFITABILITY_REBALANCE_COLUMNS`;
        # version 13 every read but `trial_rebalance_counts`; version 14 every
        # read but the version-15 columns and the `*_period` metric rows;
        # version 15 every read but the lab tables (`lab_schema.require_lab`
        # raises `LabNotInitialised`); version 16 serves fact, registry and lab
        # reads, but every journal read raises `SchemaVersionError`
        # (`store.journal.require_journal`, naming the fix): the eight expanded
        # tables lack `book_id`; version 17 serves every read (a data-release
        # row cannot exist there, and nothing reads `trials.development_boundary`
        # before T142b); version 18 every read but `journal.alerts_for` (no
        # `alerts.book_id`), which only the writing `Alerter` calls; version 19
        # every read (no shakedown row can exist there); version 20 every read
        # but `filing_events`; version 21 every read (no operations row can exist);
        # version 22 every read but `rates`; version 23 every read but
        # `borrow_status`; version 24 every read but the two version-25 columns
        # `adjustments.broker_activity_id` and `paper_windows.activities_seen_json`
        # (the booked-fee activity's `explanations_as_of` names one), which a
        # version-24 store lacks; version 25 every read (no `filing_name` row
        # can exist there, and no read depends on the provenance `CHECK`);
        # version 26 every read; version 27 every read but `symbol_changes`;
        # version 28 every read; version 29 every read but `openfigi_types` and
        # `successor_chains`; version 30 every read but `successor_chains`;
        # version 31 every read (no `pending_unresolved` event can exist there);
        # version 32 every read (no `cost_level_kind` column: the backtest page
        # falls back to `base`/`ladder` by each level);
        # version 33 every read (no short reason can exist there); version 34
        # every read but `mergers`; versions 35 and 36 every read (the break
        # readers find no `reconcile_breaks` at 35 or 36 and return no event);
        # version 37 every read but `journal.plans_for`, which requires the
        # version-38 intersection columns on `paper_plans` (and hence `paper
        # report`, `paper check` and Operations need a migrated store);
        # version 40 every read (no `not_computable` verdict can exist there,
        # #2617); version 41 every read (only the writing SEC ticker ingest
        # names `snapshot_sightings`, #2295); version 43 every existing read
        # (no `research_exposures` or `trial_results.n_exposure` until 44,
        # T355); version 46 every read but `journal.resume_invocations` (no
        # `book_id` until 47, #2490), which only the writing `switch.release`
        # and `collect` read; version 47 every read (`classifications_as_of`
        # returns no `issuer_class` column there, which readers take as no tag,
        # #3076); version 48 every read (no `retracted_rows` until 49, #3281:
        # `store.retracted_rows` finds no table there and reports no retraction);
        # version 49 every read (only a write needs the widened `CHECK`, #4024);
        # version 50 every read (`underived_as_of` finds no `underived_checks`
        # and reads the latest run alone, #4050); version 51 every read (no
        # `work_units` until 52; nothing reads it before DP5, #4056).

        return
    if max_version == _PRE_ACTION_IDENTITY_VERSION:
        raise SchemaVersionError(
            f"store has schema version {max_version}, this code expects "
            f"{CURRENT_SCHEMA_VERSION}, and a read-only connection does not migrate "
            "(run any writing command to migrate the store)"
        )
    if max_version is None or max_version == _PRE_REGISTRY_VERSION:
        found = "no schema" if max_version is None else f"schema version {max_version}"
        raise RegistryNotInitialised(
            f"store has {found}; the trial registry needs version "
            f"{CURRENT_SCHEMA_VERSION}, and a read-only connection does not migrate "
            "(run any writing command to migrate the store)"
        )
    raise SchemaVersionError(
        f"store schema_version is {max_version}, this code expects {CURRENT_SCHEMA_VERSION}"
    )


def in_transaction(conn: duckdb.DuckDBPyConnection) -> bool:
    """Whether `conn` has an explicit transaction open. In autocommit mode
    every statement runs in a transaction of its own, so two statements in
    a row see different ids; inside an open transaction they share one.
    (Probing with `BEGIN` is not an option: a failed `BEGIN` aborts the
    open transaction.)"""
    query = "SELECT current_transaction_id()"
    first = conn.execute(query).fetchone()
    second = conn.execute(query).fetchone()
    return first == second


@contextmanager
def atomic(conn: duckdb.DuckDBPyConnection) -> Iterator[None]:
    """Run the block in one transaction: the caller's if one is open (it
    commits or rolls back), else a new one committed on success and rolled
    back on any exception."""
    if in_transaction(conn):
        yield
        return
    conn.execute("BEGIN TRANSACTION")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


#: Where `_migrate_action_identity` builds the version-4 table before it
#: takes the name `corporate_actions`.
_ACTIONS_STAGING_TABLE = "corporate_actions_v4"

#: The `corporate_actions` columns at versions 2 and 3, all kept by the
#: version-4 migration.
_PRE_IDENTITY_ACTION_COLUMNS = (
    "security_id",
    "action_type",
    "ex_date",
    "ratio_or_amount",
    "announced_at",
    "known_at",
    "ingested_at",
    "source",
    "provenance",
)


def _migrate_action_identity(conn: duckdb.DuckDBPyConnection) -> None:
    """Rebuild a version-2/3 `corporate_actions` with the version-4 DDL
    (module docstring, "Schema versions"). Every row is kept; the new
    columns take their defaults (`''`, `FALSE`). The identity index is
    created afterwards by `init_schema`'s DDL pass. Runs inside
    `init_schema`'s transaction."""
    staging_ddl = _CREATE_CORPORATE_ACTIONS.replace(
        "CREATE TABLE IF NOT EXISTS corporate_actions (",
        f"CREATE TABLE {_ACTIONS_STAGING_TABLE} (",
        1,
    )
    columns = ", ".join(_PRE_IDENTITY_ACTION_COLUMNS)
    conn.execute(staging_ddl)
    conn.execute(
        f"INSERT INTO {_ACTIONS_STAGING_TABLE} ({columns}) SELECT {columns} FROM corporate_actions"
    )
    conn.execute("DROP TABLE corporate_actions")
    conn.execute(f"ALTER TABLE {_ACTIONS_STAGING_TABLE} RENAME TO corporate_actions")


#: Where `_migrate_order_event_reasons` builds the version-6 table before it
#: takes the name `order_events`.
_ORDER_EVENTS_STAGING_TABLE = "order_events_v6"


def _migrate_order_event_reasons(conn: duckdb.DuckDBPyConnection) -> None:
    """Rebuild a version-5 `order_events` with the version-6 DDL (module
    docstring, "Schema versions"), every row kept. Raises `SchemaVersionError`
    before any change if a stored reason is outside `ORDER_EVENT_REASONS`: that
    row needs the owner's look, not a silent rewrite. Runs inside
    `init_schema`'s transaction."""
    allowed = ", ".join("?" for _ in ORDER_EVENT_REASONS)
    stray = conn.execute(
        "SELECT DISTINCT reason FROM order_events "
        f"WHERE reason IS NOT NULL AND reason NOT IN ({allowed}) ORDER BY reason",
        list(ORDER_EVENT_REASONS),
    ).fetchall()
    if stray:
        found = ", ".join(repr(reason) for (reason,) in stray)
        raise SchemaVersionError(
            f"order_events holds reasons outside {ORDER_EVENT_REASONS}: {found}; "
            f"the store stays at version {_PRE_ORDER_EVENT_REASON_VERSION} until "
            "they are resolved"
        )
    staging_ddl = _CREATE_ORDER_EVENTS.replace(
        "CREATE TABLE IF NOT EXISTS order_events (",
        f"CREATE TABLE {_ORDER_EVENTS_STAGING_TABLE} (",
        1,
    )
    conn.execute(staging_ddl)
    # Readers break `known_at` ties on rowid (the halt path's `cancel_requested`
    # and `cancel_noop` share a stamp), so the copy keeps the insertion order.
    conn.execute(
        f"INSERT INTO {_ORDER_EVENTS_STAGING_TABLE} BY NAME "
        "SELECT * FROM order_events ORDER BY rowid"
    )
    conn.execute("DROP TABLE order_events")
    conn.execute(f"ALTER TABLE {_ORDER_EVENTS_STAGING_TABLE} RENAME TO order_events")


#: Where `_migrate_decision_reasons` builds the version-7 table before it takes
#: the name `decisions`.
_DECISIONS_STAGING_TABLE = "decisions_v7"


def _migrate_decision_reasons(conn: duckdb.DuckDBPyConnection) -> None:
    """Rebuild a version-6 `decisions` (or a version-5 one: the table did not
    change at version 6) with the version-7 DDL (module docstring, "Schema
    versions"), every row kept. Raises `SchemaVersionError` before any change of
    its own if a stored reason is outside `DECISION_REASONS`; `init_schema`'s
    transaction rolls back any earlier step. Runs inside that transaction."""
    allowed = ", ".join("?" for _ in DECISION_REASONS)
    stray = conn.execute(
        "SELECT DISTINCT reason FROM decisions "
        f"WHERE reason IS NOT NULL AND reason NOT IN ({allowed}) ORDER BY reason",
        list(DECISION_REASONS),
    ).fetchall()
    if stray:
        found = ", ".join(repr(reason) for (reason,) in stray)
        raise SchemaVersionError(
            f"decisions holds reasons outside {DECISION_REASONS}: {found}; the store "
            "stays at its version until they are resolved"
        )
    staging_ddl = _CREATE_DECISIONS.replace(
        "CREATE TABLE IF NOT EXISTS decisions (",
        f"CREATE TABLE {_DECISIONS_STAGING_TABLE} (",
        1,
    )
    conn.execute(staging_ddl)
    # Keep the insertion order, as `_migrate_order_event_reasons` does.
    conn.execute(
        f"INSERT INTO {_DECISIONS_STAGING_TABLE} BY NAME SELECT * FROM decisions ORDER BY rowid"
    )
    conn.execute("DROP TABLE decisions")
    conn.execute(f"ALTER TABLE {_DECISIONS_STAGING_TABLE} RENAME TO decisions")


#: Where `_migrate_resume_flags` builds the version-8 table before it takes the
#: name `resume_invocations`.
_RESUME_INVOCATIONS_STAGING_TABLE = "resume_invocations_v8"


def _migrate_resume_flags(conn: duckdb.DuckDBPyConnection) -> None:
    """Rebuild a version-5, 6 or 7 `resume_invocations` (the table did not change
    from version 5 to 7) with the version-8 DDL (module docstring, "Schema
    versions"), every row kept in insertion order with `accept_rejections =
    FALSE`: no resume before version 8 could be given the flag. Runs inside
    `init_schema`'s transaction."""
    staging_ddl = _CREATE_RESUME_INVOCATIONS.replace(
        "CREATE TABLE IF NOT EXISTS resume_invocations (",
        f"CREATE TABLE {_RESUME_INVOCATIONS_STAGING_TABLE} (",
        1,
    )
    conn.execute(staging_ddl)
    conn.execute(
        f"INSERT INTO {_RESUME_INVOCATIONS_STAGING_TABLE} BY NAME "
        "SELECT *, FALSE AS accept_rejections FROM resume_invocations ORDER BY rowid"
    )
    conn.execute("DROP TABLE resume_invocations")
    conn.execute(f"ALTER TABLE {_RESUME_INVOCATIONS_STAGING_TABLE} RENAME TO resume_invocations")


#: Where `_migrate_settle_order` builds the version-9 tables before they take
#: their names.
_ORDER_EVENTS_V9_STAGING_TABLE = "order_events_v9"
_OVERRIDES_STAGING_TABLE = "overrides_v9"

#: The `overrides` columns before version 9 (#571), copied by name.
_PRE_SETTLE_OVERRIDE_COLUMNS: tuple[str, ...] = (
    "override_id",
    "window_id",
    "made_at",
    "rebalance_session",
    "security_id",
    "kind",
    "reason",
    "known_at",
    "ingested_at",
)


def _migrate_settle_order(conn: duckdb.DuckDBPyConnection) -> None:
    """Rebuild a version-5 to 8 `order_events` and `overrides` with the version-9
    DDL (module docstring, "Schema versions"), every row kept in insertion order,
    each `overrides` row with `client_order_id = NULL`. Both `CHECK` sets only
    grow, so no stored row can be refused. Runs inside `init_schema`'s
    transaction."""
    conn.execute(
        _CREATE_ORDER_EVENTS.replace(
            "CREATE TABLE IF NOT EXISTS order_events (",
            f"CREATE TABLE {_ORDER_EVENTS_V9_STAGING_TABLE} (",
            1,
        )
    )
    # Keep the insertion order, as `_migrate_order_event_reasons` does.
    conn.execute(
        f"INSERT INTO {_ORDER_EVENTS_V9_STAGING_TABLE} BY NAME "
        "SELECT * FROM order_events ORDER BY rowid"
    )
    conn.execute("DROP TABLE order_events")
    conn.execute(f"ALTER TABLE {_ORDER_EVENTS_V9_STAGING_TABLE} RENAME TO order_events")
    conn.execute(
        _CREATE_OVERRIDES.replace(
            "CREATE TABLE IF NOT EXISTS overrides (",
            f"CREATE TABLE {_OVERRIDES_STAGING_TABLE} (",
            1,
        )
    )
    columns = ", ".join(_PRE_SETTLE_OVERRIDE_COLUMNS)
    conn.execute(
        f"INSERT INTO {_OVERRIDES_STAGING_TABLE} ({columns}) "
        f"SELECT {columns} FROM overrides ORDER BY rowid"
    )
    conn.execute("DROP TABLE overrides")
    conn.execute(f"ALTER TABLE {_OVERRIDES_STAGING_TABLE} RENAME TO overrides")


def _migrate_retracted(conn: duckdb.DuckDBPyConnection) -> None:
    """Rebuild each `RETRACTABLE_TABLES` table that lacks `retracted` with its
    version-11 DDL (module docstring, "Schema versions"), every row kept in
    insertion order with `retracted = FALSE` (no row before version 11 could
    retract anything), so every as-of read returns what it did before. A
    fresh store's tables come from `_TABLE_DDL` (the version-4 shape) and are
    rebuilt empty. Idempotent: a table that has the column is left alone.
    Runs inside `init_schema`'s transaction, after its DDL pass."""
    for table in RETRACTABLE_TABLES:
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')").fetchall()}
        if "retracted" in columns:
            continue
        staging = f"{table}_v11"
        conn.execute(
            _RETRACTION_TABLE_DDL[table].replace(
                f"CREATE TABLE IF NOT EXISTS {table} (", f"CREATE TABLE {staging} (", 1
            )
        )
        conn.execute(
            f"INSERT INTO {staging} BY NAME "
            f"SELECT *, FALSE AS retracted FROM {table} ORDER BY rowid"
        )
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {staging} RENAME TO {table}")


def _migrate_filing_name(conn: duckdb.DuckDBPyConnection) -> None:
    """Rebuild `listings` and `classifications` with their version-26 DDL
    (`_FILING_NAME_TABLE_DDL`; module docstring, "Schema versions", #1597,
    T184d): the pinned version-4 shape plus `filing_name` in the provenance
    `CHECK`, so the store accepts a listing or classification row whose
    ticker was read from a filing's own file names rather than a tagged
    fact (spec "Amendment 2026-10-12 (#1597)"). Every row is kept in
    insertion order and byte-identical: the `CHECK` only widens, so no
    stored row can be refused and every as-of read returns what it did
    before. A fresh store's two tables come from `_TABLE_DDL` (the
    version-4 shape, `listings`'s with `retracted` from
    `_migrate_retracted`) and are rebuilt empty, as that migration rebuilds
    them. Idempotent: a table whose provenance `CHECK` already allows
    `filing_name` is left alone, as `_migrate_retracted` tests `retracted`.
    Runs inside `init_schema`'s transaction, after `_migrate_retracted`, so
    `listings` already carries `retracted` when it is rebuilt."""
    for table, ddl in _FILING_NAME_TABLE_DDL.items():
        check = conn.execute(
            "SELECT constraint_text FROM duckdb_constraints() WHERE database_name = "
            "current_database() AND schema_name = current_schema() AND table_name = ? "
            "AND constraint_type = 'CHECK' AND constraint_column_names[1] = 'provenance'",
            [table],
        ).fetchone()
        if check is not None and "'filing_name'" in (check[0] or ""):
            continue
        staging = f"{table}_v25"
        conn.execute(
            ddl.replace(f"CREATE TABLE IF NOT EXISTS {table} (", f"CREATE TABLE {staging} (", 1)
        )
        conn.execute(f"INSERT INTO {staging} BY NAME SELECT * FROM {table} ORDER BY rowid")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {staging} RENAME TO {table}")


def _migrate_cash_in_lieu_kind(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 27 (module docstring, "Schema versions"; #1627): widen
    `adjustments.kind` with `cash_in_lieu` so the ledger books a stock
    dividend's fractional-share cash in lieu by its broker `CIL` activity id.
    DuckDB cannot widen a `CHECK` in place, so rebuild `adjustments` with its
    version-27 DDL (`_CREATE_ADJUSTMENTS`; the `broker_activity_id` column and
    `fee_cash` already in it from versions 25 and 26), every row kept in
    insertion order and byte-identical: the `CHECK` only widens, so no stored
    row can be refused and none can be a `cash_in_lieu` yet. Idempotent: a
    `kind` `CHECK` that already allows `cash_in_lieu` (a fresh store, or one
    already migrated) is left alone, as `_migrate_filing_name` tests its
    `provenance` `CHECK`. Runs inside `init_schema`'s transaction, after
    `_migrate_filing_name` and `_migrate_fee_activities`."""
    check = conn.execute(
        "SELECT constraint_text FROM duckdb_constraints() WHERE database_name = "
        "current_database() AND schema_name = current_schema() AND table_name = 'adjustments' "
        "AND constraint_type = 'CHECK' AND constraint_column_names[1] = 'kind'",
        [],
    ).fetchone()
    if check is not None and "'cash_in_lieu'" in (check[0] or ""):
        return
    conn.execute(
        _CREATE_ADJUSTMENTS.replace(
            "CREATE TABLE IF NOT EXISTS adjustments (", "CREATE TABLE adjustments_v27 (", 1
        )
    )
    conn.execute("INSERT INTO adjustments_v27 BY NAME SELECT * FROM adjustments ORDER BY rowid")
    conn.execute("DROP TABLE adjustments")
    conn.execute("ALTER TABLE adjustments_v27 RENAME TO adjustments")


def _migrate_merger_receipt_kind(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 36: widen `adjustments.kind`, preserving rows in insertion order."""
    check = conn.execute(
        "SELECT constraint_text FROM duckdb_constraints() WHERE database_name = "
        "current_database() AND schema_name = current_schema() AND table_name = 'adjustments' "
        "AND constraint_type = 'CHECK' AND constraint_column_names[1] = 'kind'",
        [],
    ).fetchone()
    if check is not None and "'merger_receipt'" in (check[0] or ""):
        return
    conn.execute(
        _CREATE_ADJUSTMENTS.replace(
            "CREATE TABLE IF NOT EXISTS adjustments (", "CREATE TABLE adjustments_v36 (", 1
        )
    )
    conn.execute("INSERT INTO adjustments_v36 BY NAME SELECT * FROM adjustments ORDER BY rowid")
    conn.execute("DROP TABLE adjustments")
    conn.execute("ALTER TABLE adjustments_v36 RENAME TO adjustments")


def _add_nullable_int_columns(
    conn: duckdb.DuckDBPyConnection, table: str, columns: tuple[str, ...]
) -> None:
    """Add each name in `columns` to `table` as a nullable `INTEGER` where
    missing, by `ALTER TABLE` (NULL on every existing row). Idempotent: a
    column already present is left alone. Shared by `_migrate_n_research`
    and `_migrate_profitability_rebalance_counts`, whose own docstrings carry
    each column's schema-version story; this helper has none of its own.
    Runs inside `init_schema`'s transaction, after its DDL pass."""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')").fetchall()}
    for column in columns:
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} INTEGER")


def _migrate_n_research(conn: duckdb.DuckDBPyConnection) -> None:
    """Add `trial_results.n_research INTEGER` (nullable, NULL on every existing
    row) where it is missing (module docstring, "Schema versions", version 12).
    `_REGISTRY_TABLE_DDL` keeps its version-4 pin, so a fresh store gets the
    column here too. Runs inside `init_schema`'s transaction, after its DDL
    pass."""
    _add_nullable_int_columns(conn, "trial_results", (N_RESEARCH_COLUMN,))


def _migrate_list_position(conn: duckdb.DuckDBPyConnection) -> None:
    """Add the nullable `list_position` to the filing-index tables (version 46)."""
    for table in ("filing_index", "filing_index_pending"):
        _add_nullable_int_columns(conn, table, ("list_position",))


def _migrate_resume_book(conn: duckdb.DuckDBPyConnection) -> None:
    """Add the nullable `resume_invocations.book_id` (version 47, #2490), NULL on
    every existing row. Runs inside `init_schema`'s transaction, after its DDL
    pass (a pre-journal store gets the column from the DDL)."""
    existing = {
        row[1] for row in conn.execute("PRAGMA table_info('resume_invocations')").fetchall()
    }
    if "book_id" not in existing:
        conn.execute("ALTER TABLE resume_invocations ADD COLUMN book_id VARCHAR")


def _migrate_retracted_rows_check(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 50 (module docstring, "Schema versions"; #4024, T425): rebuild
    `retracted_rows` with its `table_name` `CHECK` widened by `securities` and
    `successor_chains`, every row kept with its `retraction_id`. Runs on a
    version-49 store only, inside `init_schema`'s transaction after the DDL pass
    (which leaves the old table in place); a fresh store is created widened."""
    staging = "retracted_rows_v50"
    conn.execute(f"DROP TABLE IF EXISTS {staging}")
    conn.execute(
        _CREATE_RETRACTED_ROWS.replace(
            "CREATE TABLE IF NOT EXISTS retracted_rows (", f"CREATE TABLE {staging} (", 1
        )
    )
    conn.execute(f"INSERT INTO {staging} BY NAME SELECT * FROM retracted_rows ORDER BY rowid")
    conn.execute("DROP TABLE retracted_rows")
    conn.execute(f"ALTER TABLE {staging} RENAME TO retracted_rows")
    forget_column_types(conn)


def _migrate_issuer_class(conn: duckdb.DuckDBPyConnection) -> None:
    """Add the nullable `classifications.issuer_class` (version 48, #3076), NULL
    on every existing row. Runs inside `init_schema`'s transaction after
    `_migrate_filing_name` (whose version-26 rebuild keeps the pinned shape), so
    a fresh store gets the column here too. Idempotent."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info('classifications')").fetchall()}
    if "issuer_class" not in existing:
        conn.execute("ALTER TABLE classifications ADD COLUMN issuer_class VARCHAR")


def _migrate_n_exposure(conn: duckdb.DuckDBPyConnection) -> None:
    """Add the nullable desk-read share of N without rebuilding old results."""
    _add_nullable_int_columns(conn, "trial_results", (N_EXPOSURE_COLUMN,))


def _migrate_profitability_rebalance_counts(conn: duckdb.DuckDBPyConnection) -> None:
    """Add each of `PROFITABILITY_REBALANCE_COLUMNS` to `trial_rebalances`
    (nullable `INTEGER`, NULL on every existing row) where missing (module
    docstring, "Schema versions", version 13). `_REGISTRY_TABLE_DDL` keeps its
    version-4 pin, so a fresh store gets the columns here too. Runs inside
    `init_schema`'s transaction, after its DDL pass."""
    _add_nullable_int_columns(conn, "trial_rebalances", PROFITABILITY_REBALANCE_COLUMNS)


#: `trial_rebalances` and `paper_plans` each gain these, name to type, in
#: version 38 (plan T241): the kept classes checked against the assets snapshot,
#: and whether the intersection was skipped for want of a snapshot at `t`.
_ASSETS_INTERSECTION_COLUMNS: Final = (
    ("n_assets_intersected", "INTEGER"),
    ("assets_intersection_skipped", "BOOLEAN"),
)


def _migrate_assets_intersection(conn: duckdb.DuckDBPyConnection) -> None:
    """Add each of `_ASSETS_INTERSECTION_COLUMNS` to `trial_rebalances` and
    `paper_plans` (NULL on every existing row) where missing (module docstring,
    "Schema versions", version 38). Idempotent: a column already present is left
    alone. `_REGISTRY_TABLE_DDL` and `_JOURNAL_TABLE_DDL` keep their pins, so a
    fresh store gets the columns here too. Runs inside `init_schema`'s
    transaction, after its DDL pass."""
    for table in ("trial_rebalances", "paper_plans"):
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')").fetchall()}
        for column, column_type in _ASSETS_INTERSECTION_COLUMNS:
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")


#: Where `_migrate_signal_reasons` builds the version-14 table before it takes
#: the name `signals`.
_SIGNALS_STAGING_TABLE = "signals_v14"


def _migrate_signal_reasons(conn: duckdb.DuckDBPyConnection) -> None:
    """Rebuild a version-5 to 13 `signals` with the version-14 reason `CHECK`
    (module docstring, "Schema versions"), every row kept in insertion order.
    The `CHECK` only widens, so no stored row can be refused. Runs inside
    `init_schema`'s transaction, before its DDL pass."""
    conn.execute(
        _CREATE_SIGNALS.replace(
            "CREATE TABLE IF NOT EXISTS signals (",
            f"CREATE TABLE {_SIGNALS_STAGING_TABLE} (",
            1,
        )
    )
    # Keep the insertion order, as `_migrate_order_event_reasons` does.
    conn.execute(
        f"INSERT INTO {_SIGNALS_STAGING_TABLE} BY NAME SELECT * FROM signals ORDER BY rowid"
    )
    conn.execute("DROP TABLE signals")
    conn.execute(f"ALTER TABLE {_SIGNALS_STAGING_TABLE} RENAME TO signals")


def _relax_no_history_count(conn: duckdb.DuckDBPyConnection) -> None:
    """Drop the NOT NULL on `trial_rebalances.n_excluded_no_history` where it
    is still there (version 14): the column is NULL for a family that does not
    report the count. `_REGISTRY_TABLE_DDL` keeps its version-4 pin, so a fresh
    store loses it here too. Idempotent. Runs inside `init_schema`'s
    transaction, after its DDL pass."""
    notnull = {
        row[1]: bool(row[3])
        for row in conn.execute("PRAGMA table_info('trial_rebalances')").fetchall()
    }
    if notnull["n_excluded_no_history"]:
        conn.execute(
            "ALTER TABLE trial_rebalances ALTER COLUMN n_excluded_no_history DROP NOT NULL"
        )


def _migrate_rebalance_counts(conn: duckdb.DuckDBPyConnection) -> None:
    """Fill `trial_rebalance_counts` from a pre-version-14 store's fixed count
    columns (module docstring, "Schema versions", version 14): for each
    `(trial_id, session)`, its lowest-cost `trial_rebalances` row gives one row
    per `REBALANCE_COUNT_COLUMNS` column that is not NULL (a plan's counts are
    the same at every level). Runs inside `init_schema`'s transaction, after
    `_migrate_profitability_rebalance_counts` (so every column exists) and
    only on a store migrating from an earlier version."""
    selects = " UNION ALL ".join(
        f"SELECT trial_id, session, '{column}' AS name, {column} AS value "
        f"FROM base WHERE {column} IS NOT NULL"
        for column in REBALANCE_COUNT_COLUMNS
    )
    conn.execute(
        f"INSERT INTO {REBALANCE_COUNTS_TABLE_NAME} (trial_id, session, name, value) "
        "WITH base AS (SELECT * FROM trial_rebalances QUALIFY row_number() OVER "
        "(PARTITION BY trial_id, session ORDER BY cost_per_side_bps) = 1) "
        f"{selects}"
    )


#: Every `trial_metrics` key version 15 renames, Phase 3 name to period name.
PERIOD_KEY_RENAMES: Final[dict[str, str]] = {
    "sharpe_monthly": "sharpe_period",
    "sharpe_monthly_excess_spy": "sharpe_period_excess_spy",
    "turnover_monthly": "turnover_period",
    "skew_monthly": "skew_period",
    "kurtosis_monthly": "kurtosis_period",
    "skew_monthly_excess_spy": "skew_period_excess_spy",
    "kurtosis_monthly_excess_spy": "kurtosis_period_excess_spy",
    "n_months": "n_periods",
}

#: Every trial before version 15 rebalanced at `month_end`: its periods per year
#: (`backtest.schedule.MONTHS_PER_YEAR`, which this leaf module does not import).
_PHASE3_PERIODS_PER_YEAR: Final = 12

#: The columns version 15 adds, by table: (name, type, value on existing rows).
_PERIOD_COLUMNS: Final[dict[str, tuple[tuple[str, str, str | None], ...]]] = {
    "trials": (
        ("detail_level", "VARCHAR", "full"),
        ("data_vintage", "TIMESTAMPTZ", None),
        ("code_tree_sha256", "VARCHAR", None),
    ),
    "trial_results": (("sharpe_unit", "VARCHAR", None),),
}


def _migrate_period_columns(conn: duckdb.DuckDBPyConnection) -> None:
    """Add each version-15 column where missing (module docstring, "Schema
    versions", version 15): by `ALTER TABLE`, `detail_level` with a `'full'`
    default dropped straight after (so every existing row reads `full` without an
    `UPDATE`, and no later insert inherits it), the rest NULL. Idempotent.
    `_REGISTRY_TABLE_DDL` keeps its version-4 pin, so a fresh store gets the
    columns here too. Runs inside `init_schema`'s transaction, after its DDL
    pass."""
    for table, columns in _PERIOD_COLUMNS.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')").fetchall()}
        for name, type_, existing_value in columns:
            if name in existing:
                continue
            if existing_value is None:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {type_}")
                continue
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {name} {type_} DEFAULT '{existing_value}'"
            )
            conn.execute(f"ALTER TABLE {table} ALTER COLUMN {name} DROP DEFAULT")


def _migrate_period_metrics(conn: duckdb.DuckDBPyConnection) -> None:
    """Insert the period-key rows for every existing trial (module docstring,
    "Schema versions", version 15): each `PERIOD_KEY_RENAMES` row copied under
    its new name, `periods_per_year = 12` beside every `n_months` row,
    `turnover_annual = 12 * turnover_monthly` and `sharpe_annual_excess_spy =
    sqrt(12) * sharpe_monthly_excess_spy`. The old rows stay. Runs inside
    `init_schema`'s transaction, only on a store migrating from version 14 or
    earlier."""
    renames = ", ".join(f"('{old}', '{new}')" for old, new in PERIOD_KEY_RENAMES.items())
    ppy = _PHASE3_PERIODS_PER_YEAR
    conn.execute(
        "INSERT INTO trial_metrics (trial_id, series, cost_per_side_bps, metric, value) "
        f"WITH renames(old, new) AS (VALUES {renames}) "
        "SELECT m.trial_id, m.series, m.cost_per_side_bps, r.new, m.value "
        "FROM trial_metrics m JOIN renames r ON m.metric = r.old "
        f"UNION ALL SELECT trial_id, series, cost_per_side_bps, 'periods_per_year', {ppy}.0 "
        "FROM trial_metrics WHERE metric = 'n_months' "
        f"UNION ALL SELECT trial_id, series, cost_per_side_bps, 'turnover_annual', {ppy} * value "
        "FROM trial_metrics WHERE metric = 'turnover_monthly' "
        "UNION ALL SELECT trial_id, series, cost_per_side_bps, 'sharpe_annual_excess_spy', "
        f"sqrt({ppy}) * value FROM trial_metrics WHERE metric = 'sharpe_monthly_excess_spy'"
    )


def _migrate_cost_level_kind(conn: duckdb.DuckDBPyConnection) -> None:
    """Rebuild `trial_metrics` with its version-33 DDL
    (`_COST_LEVEL_KIND_TABLE_DDL`; module docstring, "Schema versions", #1792,
    plan T210b): the pinned version-4 shape plus the NOT NULL
    `cost_level_kind` column with its `CHECK`. DuckDB cannot add a NOT NULL
    column with a table `CHECK` in place, so every row is copied into a staging
    table in insertion order, backfilled `base` where the row's
    `cost_per_side_bps` equals its trial's hypothesis's stored
    `costs.per_side_bps` (its flat `params_json`) and `ladder` elsewhere, then
    the tables are swapped. No value moves and the `UNIQUE` is unchanged. A
    fresh store's table comes from `_REGISTRY_TABLE_DDL` (the version-4 shape)
    and is rebuilt empty here. Idempotent: a table that has the column is left
    alone. Runs inside `init_schema`'s transaction, after the DDL pass and
    after `_migrate_period_metrics`, so its period rows are labelled too."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info('trial_metrics')").fetchall()}
    if "cost_level_kind" in columns:
        return
    staging = "trial_metrics_v33"
    conn.execute(
        _COST_LEVEL_KIND_TABLE_DDL.replace(
            "CREATE TABLE IF NOT EXISTS trial_metrics (", f"CREATE TABLE {staging} (", 1
        )
    )
    conn.execute(
        "INSERT INTO trial_metrics_v33 BY NAME "
        "SELECT m.trial_id, m.series, m.cost_per_side_bps, "
        "CASE WHEN m.cost_per_side_bps = "
        f"json_extract(h.params_json, '{_BASE_COST_JSON_PATH}')::DOUBLE "
        "THEN 'base' ELSE 'ladder' END AS cost_level_kind, "
        "m.metric, m.value "
        "FROM trial_metrics m JOIN trials t ON t.trial_id = m.trial_id "
        "LEFT JOIN hypotheses h ON h.hypothesis_id = t.hypothesis_id "
        "ORDER BY m.rowid"
    )
    conn.execute("DROP TABLE trial_metrics")
    conn.execute(f"ALTER TABLE {staging} RENAME TO trial_metrics")


def _migrate_lab(conn: duckdb.DuckDBPyConnection) -> None:
    """The lab migration (module docstring, "Schema versions", version 16):
    `lab_schema.apply_lab_schema`, then, from the `hypotheses` rows that exist
    now, one `pre_lab_hypotheses` row per hypothesis, one
    `hypothesis_fingerprints` row per hypothesis (`frozen.fingerprint` over
    `frozen.frozen_values`, duplicates kept) and one `family_rules` row per
    family from its earliest hypothesis, with the live `Settings` caps
    (`config.get_settings`, read only when a hypothesis exists), the
    `FAMILY_PARENTS` parent and a NULL SR* seed. Registers no hypothesis.
    Runs inside `init_schema`'s transaction, only on a store migrating from
    version 15 or earlier, so a failure leaves the store at its old version.

    The lab modules import this one, so they are imported here, at call
    time."""
    from tradepartner import config
    from tradepartner.backtest import frozen
    from tradepartner.store import lab_registry, lab_schema, registry

    lab_schema.apply_lab_schema(conn)
    ids = [
        hypothesis_id
        for (hypothesis_id,) in conn.execute(
            "SELECT hypothesis_id FROM hypotheses ORDER BY hypothesis_id"
        ).fetchall()
    ]
    if not ids:
        return
    marked_at = utc_now()
    conn.executemany(
        "INSERT INTO pre_lab_hypotheses (hypothesis_id, marked_at) VALUES (?, ?)",
        [[hypothesis_id, marked_at] for hypothesis_id in ids],
    )
    earliest: dict[str, registry.HypothesisRecord] = {}
    for hypothesis_id in ids:
        record = registry.get_hypothesis_by_id(conn, hypothesis_id)
        fingerprint = frozen.fingerprint(
            record.family, frozen.frozen_values(record), record.in_sample_start
        )
        lab_registry.write_fingerprint(conn, hypothesis_id, fingerprint)
        earliest.setdefault(record.family, record)
    settings = config.get_settings()
    parents: dict[str, str | None] = {
        str(family): parent for family, parent in config.FAMILY_PARENTS.items()
    }
    for family, record in earliest.items():
        lab_registry.write_family_rules(
            conn,
            family=family,
            first_hypothesis_id=record.hypothesis_id,
            parent_family=parents.get(family),
            holdout_start=record.holdout_start,
            holdout_end=record.holdout_end,
            in_sample_start=record.in_sample_start,
            fixed_params={
                key: value
                for key, value in frozen.frozen_values(record).items()
                if key.startswith(config.FORBIDDEN_AXIS_PREFIXES)
            },
            sr_star_seed_annual=None,
            settings=settings,
        )


#: The eight journal tables ADR 0015 seams 1 to 3 expand at schema version 17,
#: each with the version-17 DDL `_migrate_expansion_seams` rebuilds it from.
_EXPANSION_SEAM_TABLE_DDL: Final[dict[str, str]] = {
    "paper_windows": _CREATE_PAPER_WINDOWS,
    "decisions": _CREATE_DECISIONS,
    "orders": _CREATE_ORDERS,
    "positions_daily": _CREATE_POSITIONS_DAILY,
    "lots": _CREATE_LOTS,
    "disposals": _CREATE_DISPOSALS,
    "adjustments": _CREATE_ADJUSTMENTS,
    "reconciliations": _CREATE_RECONCILIATIONS,
}


def _migrate_expansion_seams(conn: duckdb.DuckDBPyConnection) -> None:
    """Rebuild each of `_EXPANSION_SEAM_TABLE_DDL`'s eight tables that lacks
    `book_id` with its version-17 DDL (module docstring, "Schema versions",
    version 17), every row kept in insertion order with the new columns at
    their defaults (`book_id = DEFAULT_BOOK_ID`, `position_side = LONG`, the
    `orders` shape from `ORDER_SHAPE_DEFAULTS`; no row before version 17 could
    hold anything else). Idempotent: a table that already has `book_id` is left
    alone, as `_migrate_retracted` tests, because an older migration rebuilding
    from the current `_CREATE_*` DDL may already have given a table the
    version-17 shape (a version-6 `decisions`). Runs inside `init_schema`'s
    transaction, after `_migrate_lab`."""
    for table, ddl in _EXPANSION_SEAM_TABLE_DDL.items():
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')").fetchall()}
        if "book_id" in columns:
            continue
        staging = f"{table}_v17"
        conn.execute(
            ddl.replace(f"CREATE TABLE IF NOT EXISTS {table} (", f"CREATE TABLE {staging} (", 1)
        )
        conn.execute(f"INSERT INTO {staging} BY NAME SELECT * FROM {table} ORDER BY rowid")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {staging} RENAME TO {table}")


#: The column version 18 adds to `trials` (ADR 0016 point 6).
_DEVELOPMENT_BOUNDARY_COLUMN: Final = "development_boundary"


def _migrate_release_kinds(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 18 (module docstring, "Schema versions"): widen
    `owner_decisions.kind` with `lab_schema.RELEASE_DECISION_KINDS` by
    `lab_schema.widen_enum` (a no-op once present; every row kept in insertion
    order) and add the nullable `trials.development_boundary DATE` where missing
    (NULL on every existing row). Idempotent; runs on a fresh or migrating
    writable store (never one already at 18), inside `init_schema`'s transaction, after
    `_migrate_expansion_seams`. `lab_schema` imports this module, so it is
    imported here, at call time."""
    from tradepartner.store import lab_schema

    lab_schema.widen_enum(conn, "owner_decisions", "kind", lab_schema.RELEASE_DECISION_KINDS)
    columns = {row[1] for row in conn.execute("PRAGMA table_info('trials')").fetchall()}
    if _DEVELOPMENT_BOUNDARY_COLUMN not in columns:
        conn.execute(f"ALTER TABLE trials ADD COLUMN {_DEVELOPMENT_BOUNDARY_COLUMN} DATE")
    forget_column_types(conn)


def _migrate_alert_books(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 19 (module docstring, "Schema versions"): rebuild `alerts` with
    its version-19 DDL where it lacks `book_id`, every row kept in insertion
    order with `book_id = DEFAULT_BOOK_ID` (no alert before version 19 can
    belong to another book) and every other column, `known_at` and
    `ingested_at` included, unchanged. Idempotent: an `alerts` that already
    has `book_id` (a version-4 store's, created from the current DDL in the
    same open) is left alone. Runs inside `init_schema`'s transaction, after
    `_migrate_release_kinds`."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info('alerts')").fetchall()}
    if "book_id" in columns:
        return
    conn.execute(
        _CREATE_ALERTS.replace(
            "CREATE TABLE IF NOT EXISTS alerts (", "CREATE TABLE alerts_v19 (", 1
        )
    )
    conn.execute("INSERT INTO alerts_v19 BY NAME SELECT * FROM alerts ORDER BY rowid")
    conn.execute("DROP TABLE alerts")
    conn.execute("ALTER TABLE alerts_v19 RENAME TO alerts")
    forget_column_types(conn)


def _migrate_shakedown_kinds(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 20 (module docstring, "Schema versions"): widen
    `owner_decisions.kind` with `lab_schema.SHAKEDOWN_DECISION_KINDS` by
    `lab_schema.widen_enum` (a no-op once present; every row kept in insertion
    order, byte-identical). Idempotent; runs on a fresh or migrating writable
    store (never one already at 20), inside `init_schema`'s transaction, after
    `_migrate_alert_books`. `lab_schema` imports this module, so it is imported
    here, at call time."""
    from tradepartner.store import lab_schema

    lab_schema.widen_enum(conn, "owner_decisions", "kind", lab_schema.SHAKEDOWN_DECISION_KINDS)
    forget_column_types(conn)


def _migrate_operations_kinds(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 22 (module docstring, "Schema versions"): widen
    `owner_decisions.kind` with `lab_schema.OPERATIONS_DECISION_KINDS` by
    `lab_schema.widen_enum`, as version 20 did (a no-op once present; every row kept
    in insertion order, byte-identical). Idempotent; runs on a fresh or migrating
    writable store (never one already at 22), inside `init_schema`'s transaction,
    after `_migrate_shakedown_kinds`. `lab_schema` imports this module, so it is
    imported here, at call time."""
    from tradepartner.store import lab_schema

    lab_schema.widen_enum(conn, "owner_decisions", "kind", lab_schema.OPERATIONS_DECISION_KINDS)
    forget_column_types(conn)


def _migrate_fee_activities(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 25 (module docstring, "Schema versions"): the ledger's booked
    `FEE` activities (#1583, T183). Rebuild `adjustments` with its version-25
    DDL where it lacks `broker_activity_id`, every row kept in insertion order
    and byte-identical but for the new `NULL` column and the `kind` `CHECK`
    widened with `fee_cash` — a broker fee is booked once by its id, so the
    column is `UNIQUE` like `fills.broker_fill_id`, and `NULL` is not indexed,
    so every pre-25 row (all `broker_activity_id` NULL) is kept and never
    collides. Add the nullable `paper_windows.activities_seen_json` where it is
    missing (`NULL` on every existing row; a plain column, so a single `ALTER`,
    as version 18 added `trials.development_boundary`). Idempotent; runs on a
    fresh or migrating writable store (never one already at 25), inside
    `init_schema`'s transaction, after `_migrate_operations_kinds`."""
    adjustment_columns = {
        row[1] for row in conn.execute("PRAGMA table_info('adjustments')").fetchall()
    }
    if "broker_activity_id" not in adjustment_columns:
        conn.execute(
            _CREATE_ADJUSTMENTS.replace(
                "CREATE TABLE IF NOT EXISTS adjustments (", "CREATE TABLE adjustments_v25 (", 1
            )
        )
        conn.execute("INSERT INTO adjustments_v25 BY NAME SELECT * FROM adjustments ORDER BY rowid")
        conn.execute("DROP TABLE adjustments")
        conn.execute("ALTER TABLE adjustments_v25 RENAME TO adjustments")
    window_columns = {
        row[1] for row in conn.execute("PRAGMA table_info('paper_windows')").fetchall()
    }
    if "activities_seen_json" not in window_columns:
        conn.execute("ALTER TABLE paper_windows ADD COLUMN activities_seen_json VARCHAR")
    forget_column_types(conn)


def _migrate_skip_reasons(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 29 (module docstring, "Schema versions"; #1813, T202a): rebuild
    `decision_events` and `order_events` with their widened reason `CHECK`s,
    every row kept in insertion order (readers break `known_at` ties on rowid).
    Raises `SchemaVersionError` before any change if a stored reason is outside
    `DECISION_EVENT_REASONS` or `ORDER_EVENT_REASONS`. Idempotent in effect:
    runs on a fresh or migrating writable store (never one already at 29),
    inside `init_schema`'s transaction, after every earlier step."""
    for table, reasons in (
        ("decision_events", DECISION_EVENT_REASONS),
        ("order_events", ORDER_EVENT_REASONS),
    ):
        allowed = ", ".join("?" for _ in reasons)
        stray = conn.execute(
            f"SELECT DISTINCT reason FROM {table} "
            f"WHERE reason IS NOT NULL AND reason NOT IN ({allowed}) ORDER BY reason",
            list(reasons),
        ).fetchall()
        if stray:
            found = ", ".join(repr(reason) for (reason,) in stray)
            raise SchemaVersionError(
                f"{table} holds reasons outside {reasons}: {found}; the store stays at "
                f"version {_PRE_SKIP_REASONS_VERSION} until they are resolved"
            )
    for table, create in (
        ("decision_events", _CREATE_DECISION_EVENTS),
        ("order_events", _CREATE_ORDER_EVENTS),
    ):
        staging = f"{table}_v29"
        conn.execute(
            create.replace(f"CREATE TABLE IF NOT EXISTS {table} (", f"CREATE TABLE {staging} (", 1)
        )
        conn.execute(f"INSERT INTO {staging} BY NAME SELECT * FROM {table} ORDER BY rowid")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {staging} RENAME TO {table}")
    forget_column_types(conn)


def _migrate_pending_unresolved(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 32 (module docstring, "Schema versions"; T202b): rebuild
    `order_events` with the status `CHECK` widened by `pending_unresolved`,
    every row kept in insertion order (readers break `known_at` ties on rowid).
    Runs on a store above version 28 and below this one (a renumber may leave
    more than one version between); a store at 28 or below is rebuilt by
    `_migrate_skip_reasons` with the current DDL, and a fresh store is created with it. Inside
    `init_schema`'s transaction, after every earlier step."""
    staging = "order_events_v32"
    conn.execute(
        _CREATE_ORDER_EVENTS.replace(
            "CREATE TABLE IF NOT EXISTS order_events (", f"CREATE TABLE {staging} (", 1
        )
    )
    conn.execute(f"INSERT INTO {staging} BY NAME SELECT * FROM order_events ORDER BY rowid")
    conn.execute("DROP TABLE order_events")
    conn.execute(f"ALTER TABLE {staging} RENAME TO order_events")
    forget_column_types(conn)


def _refuse_stray_short_reasons(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 34 guard (T228): raise `SchemaVersionError`, changing nothing, if a
    stored reason or decision kind is outside the widened sets. Runs before any
    rebuild of the three tables (so before `_migrate_pending_unresolved`)."""
    for table, column, allowed_values in (
        ("decisions", "reason", DECISION_REASONS),
        ("decisions", "decision", JOURNAL_ENUMS[("decisions", "decision")]),
        ("decision_events", "reason", DECISION_EVENT_REASONS),
        ("order_events", "reason", ORDER_EVENT_REASONS),
    ):
        marks = ", ".join("?" for _ in allowed_values)
        stray = conn.execute(
            f"SELECT DISTINCT {column} FROM {table} "
            f"WHERE {column} IS NOT NULL AND {column} NOT IN ({marks}) ORDER BY {column}",
            list(allowed_values),
        ).fetchall()
        if stray:
            found = ", ".join(repr(value) for (value,) in stray)
            raise SchemaVersionError(
                f"{table}.{column} holds values outside {allowed_values}: {found}; the "
                f"store stays at version {_PRE_SHORT_REASONS_VERSION} until they are resolved"
            )


def _migrate_short_reasons(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 34 (module docstring, "Schema versions"; T228): rebuild
    `decisions`, `decision_events` and `order_events` with their widened `CHECK`s,
    every row kept in insertion order (readers break `known_at` ties on rowid).
    Runs after `_refuse_stray_short_reasons`, inside `init_schema`'s transaction."""
    for table, create in (
        ("decisions", _CREATE_DECISIONS),
        ("decision_events", _CREATE_DECISION_EVENTS),
        ("order_events", _CREATE_ORDER_EVENTS),
    ):
        staging = f"{table}_v34"
        conn.execute(
            create.replace(f"CREATE TABLE IF NOT EXISTS {table} (", f"CREATE TABLE {staging} (", 1)
        )
        conn.execute(f"INSERT INTO {staging} BY NAME SELECT * FROM {table} ORDER BY rowid")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {staging} RENAME TO {table}")
    forget_column_types(conn)


#: Each `CHECK` version 37 widens: (table, its DDL, column, a value it adds).
_BREAK_CHECKS: tuple[tuple[str, str, str, str], ...] = (
    ("reconciliations", _CREATE_RECONCILIATIONS, "status", BREAKS_STATUS),
    ("decisions", _CREATE_DECISIONS, "decision", SKIP_RESTRICTED_REASON),
    ("adjustments", _CREATE_ADJUSTMENTS, "kind", OWNER_TRUE_UP_KIND),
    ("decision_events", _CREATE_DECISION_EVENTS, "reason", SKIP_RESTRICTED_REASON),
    ("order_events", _CREATE_ORDER_EVENTS, "reason", SKIP_RESTRICTED_REASON),
)


def _check_text(conn: duckdb.DuckDBPyConnection, table: str, column: str) -> str:
    """The text of `table`'s `CHECK` on `column` alone (empty when it has none)."""
    row = conn.execute(
        "SELECT constraint_text FROM duckdb_constraints() WHERE database_name = "
        "current_database() AND schema_name = current_schema() AND table_name = ? "
        "AND constraint_type = 'CHECK' AND list_unique(constraint_column_names) = 1 "
        "AND constraint_column_names[1] = ?",
        [table, column],
    ).fetchone()
    return "" if row is None else str(row[0] or "")


def _migrate_breaks(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 37 (module docstring, "Schema versions"; #2266, T280a): rebuild
    `reconciliations`, `decisions`, `adjustments`, `decision_events` and
    `order_events` with their widened `CHECK`s, each only where its `CHECK` lacks the new value (an
    earlier step may already have rebuilt it from the current DDL), every row kept
    in insertion order (readers break `known_at` ties on rowid). The sets only
    grow, so no stored value can fall outside them. Runs on a store at version 36
    or below, inside `init_schema`'s transaction, after every earlier step; the
    DDL pass has already created `reconcile_breaks`."""
    for table, create, column, value in _BREAK_CHECKS:
        if f"'{value}'" in _check_text(conn, table, column):
            continue
        staging = f"{table}_v37"
        conn.execute(
            create.replace(f"CREATE TABLE IF NOT EXISTS {table} (", f"CREATE TABLE {staging} (", 1)
        )
        conn.execute(f"INSERT INTO {staging} BY NAME SELECT * FROM {table} ORDER BY rowid")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {staging} RENAME TO {table}")
    forget_column_types(conn)


#: `made_by` on the `verdict_relabel` decisions the version-41 migration writes.
NOT_COMPUTABLE_RELABEL_BY: Final = "schema-41 migration"


def _rebuild_research_table(conn: duckdb.DuckDBPyConnection, table: str, create: str) -> None:
    """Rebuild research `table` from its current DDL `create` through a staging
    table, every row kept in insertion order and byte-identical."""
    staging = f"{table}_v41"
    conn.execute(
        create.replace(f"CREATE TABLE IF NOT EXISTS {table} (", f"CREATE TABLE {staging} (", 1)
    )
    conn.execute(f"INSERT INTO {staging} BY NAME SELECT * FROM {table} ORDER BY rowid")
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {staging} RENAME TO {table}")


def _migrate_not_computable(conn: duckdb.DuckDBPyConnection) -> None:
    """Version 41 (module docstring, "Schema versions"; #2617): widen
    `research_results.verdict` with `not_computable` and
    `research_decisions.kind` with `verdict_relabel`, each table rebuilt only
    where its `CHECK` lacks the value (the DDL pass creates both at their
    current shape on a store that had none), every row kept in insertion order.
    The sets only grow, so no stored value can fall outside them. Runs inside
    `init_schema`'s transaction, after the DDL pass.

    Then the one relabel (#2658, #2660, owner 2026-10-30), only when the verdict
    `CHECK` was widened here: every result with a verdict whose stored
    `primary_value`, `primary_ci_low` or `primary_ci_high` is NaN or infinite
    (how `write_result` stored them; NULL is not non-finite) gets
    `not_computable`, the verdict `compute_verdict` now gives it. Derived from
    the stored values only, nothing is recomputed, and no other column moves.
    Each relabel appends a `verdict_relabel` decision (the run, its
    registration, the old and new verdicts and the schema version in
    `values_json`, made by `NOT_COMPUTABLE_RELABEL_BY`, at the clock), and the
    count and run ids are logged."""
    if "'verdict_relabel'" not in _check_text(conn, "research_decisions", "kind"):
        _rebuild_research_table(conn, "research_decisions", _CREATE_RESEARCH_DECISIONS)
    if "'not_computable'" in _check_text(conn, "research_results", "verdict"):
        forget_column_types(conn)
        return
    non_finite = " OR ".join(
        f"NOT isfinite(x.{column})"
        for column in ("primary_value", "primary_ci_low", "primary_ci_high")
    )
    relabelled = [
        (int(run_id), None if registration_id is None else int(registration_id), str(verdict))
        for run_id, registration_id, verdict in conn.execute(
            "SELECT x.run_id, r.registration_id, x.verdict FROM research_results x "
            "LEFT JOIN research_runs r ON r.run_id = x.run_id "
            f"WHERE x.verdict IS NOT NULL AND ({non_finite}) ORDER BY x.run_id"
        ).fetchall()
    ]
    _rebuild_research_table(conn, "research_results", _CREATE_RESEARCH_RESULTS)
    if not relabelled:
        forget_column_types(conn)
        return
    conn.execute(
        "UPDATE research_results SET verdict = 'not_computable' WHERE run_id IN "
        f"({', '.join('?' for _ in relabelled)})",
        [run_id for run_id, _, _ in relabelled],
    )
    last = conn.execute("SELECT COALESCE(MAX(decision_id), 0) FROM research_decisions").fetchone()
    next_id = 1 + (0 if last is None else int(last[0]))
    at = utc_now()
    for offset, (run_id, registration_id, verdict) in enumerate(relabelled):
        values = json.dumps(
            {
                "new_verdict": "not_computable",
                "old_verdict": verdict,
                "schema_version": _PRE_NOT_COMPUTABLE_VERSION + 1,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        conn.execute(
            "INSERT INTO research_decisions (decision_id, kind, registration_id, run_id, "
            "values_json, reason, made_by, known_at) "
            "VALUES (?, 'verdict_relabel', ?, ?, ?, ?, ?, ?)",
            [
                next_id + offset,
                registration_id,
                run_id,
                values,
                "non-finite primary statistic or interval bound (#2617, #2658, #2660)",
                NOT_COMPUTABLE_RELABEL_BY,
                at,
            ],
        )
    forget_column_types(conn)
    _log.warning(
        "schema 41: relabelled %d research result(s) to not_computable: %s",
        len(relabelled),
        [(run_id, verdict) for run_id, _, verdict in relabelled],
    )


def init_schema(conn: duckdb.DuckDBPyConnection) -> None:
    """Create every store table if it does not already exist, migrating a
    version-2 to 44 store to version 45.

    Idempotent: safe to call on every process start and every test. Also
    pins the connection's session timezone to UTC and disables extension
    auto-install/auto-load (`configure_connection`) so a caller that built
    its own raw connection still gets correct `TIMESTAMPTZ` round-tripping
    and no surprise network access, and drops any cached column-type info
    for `conn` (`store.db.forget_column_types`) so `store.db.insert_row`
    never reuses type info cached before these tables existed.

    On a writable connection, in one transaction (the caller's if open): a
    fresh store gets every table and one `schema_version` row for
    `CURRENT_SCHEMA_VERSION` and no lab table; a version-44 store gains the four additive EDGAR
    index tables, preserving all earlier rows; a version-43 store also gains
    `research_exposures` and nullable `trial_results.n_exposure`;
    a version-40 or earlier store
    gets `research_results` rebuilt with `not_computable` in its verdict
    `CHECK` and `research_decisions` with `verdict_relabel` in its kind
    `CHECK` where they lack them, every row kept in insertion order, every
    verdict on a non-finite stored primary relabelled `not_computable` with a
    `verdict_relabel` decision (#2658, #2660), and a version-41 row (#2617);
    every store gets
    `trial_rebalances` and `paper_plans` each with `n_assets_intersected` and
    `assets_intersection_skipped` added (NULL on every existing row; a
    version-37 store gets a version-38 row; plan T241); every store gets
    `reconcile_breaks` created where it lacks it, and `reconciliations`,
    `decisions`, `adjustments`, `decision_events` and `order_events` rebuilt
    where their `CHECK` lacks a version-37 value, every row kept in insertion order; a
    version-36 store gets a version-37 row (#2266, T280a); every store gets
    `adjustments` rebuilt with the version-36 `merger_receipt` kind `CHECK`
    where needed, every row kept in insertion order; a version-35 store gets
    a version-36 row (#2143, T249b); every store gets
    `openfigi_types` and `successor_chains` created where it lacks them (purely
    additive; a version-29 store gets version-30 and version-31 rows, a
    version-30 store a version-31 row; #1713, T189c; #821, T187); every store gets
    `trial_metrics` rebuilt with its version-33 DDL (the `cost_level_kind`
    `CHECK` column added, every row kept and backfilled `base` or `ladder` by
    its trial's stored `costs.per_side_bps`; a version-2 to 32 store gets a
    version-33 row; #1792, T210b); every store gets
    `adjustments` rebuilt with its version-27 DDL (the `kind` `CHECK` widened
    with `cash_in_lieu`, every row kept, byte-identical; a version-2 to 26 store
    gets a version-27 row; #1627); every store gets
    `listings` and `classifications` rebuilt with `filing_name` in their
    provenance `CHECK` (every row kept, byte-identical; a version-25 store
    gets a version-26 row; #1597, T184d); every store gets
    `borrow_status` created where it lacks it (purely additive; a version-23
    store gets a version-24 row; #1506, T171); every store gets `rates`
    created where it lacks it (purely additive; a version-22 store gets a
    version-23 row; #1498, T169); every store gets
    `owner_decisions.kind` widened with `operations_book` (every row kept), and a
    version-21 store a version-22 row (#1442, T160b); every store gets
    `adjustments` rebuilt with its version-25 DDL (every row kept in insertion
    order, `broker_activity_id` NULL, the `kind` `CHECK` widened with `fee_cash`)
    and `paper_windows.activities_seen_json` added, and a version-2 to 24 store a
    version-25 row (#1583, T183); every store gets
    `filing_events` created where it lacks it (purely additive; a version-20
    store gets a version-21 row; #1358, T164b); every store gets
    `owner_decisions.kind` widened with `shakedown_span` and `shakedown_note`
    (every row kept), and a version-19 store a version-20 row (#1388, T157);
    a version-18 or earlier store
    gets `alerts` rebuilt with `book_id` where it lacks it (every row kept in
    insertion order, `book_id = 'main'`; #1370, T154) and a version-19 row;
    every store gets
    `owner_decisions.kind` widened with `data_release` and
    `development_boundary` (every row kept) and the nullable
    `trials.development_boundary`, and a version-17 store a version-18 row
    (#1319, T140b); a version-16 or earlier store
    gets each of the eight journal tables ADR 0015 seams 1 to 3 expand
    rebuilt with the version-17 DDL where it lacks `book_id` (every row kept
    in insertion order, the new columns at their defaults; #1258, T132);
    a version-2 to 15 store gets, last, the lab tables, the two widened
    enumerations and the
    `pre_lab_hypotheses`, `hypothesis_fingerprints` and `family_rules` rows
    for its existing hypotheses and families (#1195, T113); every store gets
    the version-15 columns
    (`trials.detail_level`, `full` on existing rows, `data_vintage`,
    `code_tree_sha256`; `trial_results.sharpe_unit`), and a version-2 to 14
    store the period-key `trial_metrics` rows for every existing trial and a
    version-15 row (#1179, T97); every store gets `trial_rebalance_counts`
    created and `trial_rebalances.n_excluded_no_history` made nullable, and a
    version-5 to 13 store `signals` rebuilt with the version-14 reason `CHECK`
    (every row kept), the counts table filled from its fixed count columns
    and a version-14 row (#1153, T127); every store gets `trial_rebalances`'s six
    `PROFITABILITY_REBALANCE_COLUMNS` added (NULL on every existing row),
    and a version-12 store a version-13 row (#720, #1033, T85d); every store
    gets the research-registry tables created and `trial_results.n_research`
    added (NULL on every existing row), and a version-11 store a version-12
    row (#926, T80); every store gets `securities` and `listings` rebuilt
    with `retracted` (every row kept, `FALSE`) and `master_underived`
    created, and a version-10 store a version-11 row (#859); a version-9
    store gets `statement_facts` created and a version-10 row (purely
    additive, #660); a version-8 store gets that after `order_events` and
    `overrides` are rebuilt with the version-9 sets and column (every row
    kept) and a version-9 row; a version-7 store gets that after
    `resume_invocations` is rebuilt with `accept_rejections` (every row
    kept, `FALSE`) and the `resume_acceptances` table created, and
    version-8 to version-10 rows; a version-6 store gets `decisions`
    rebuilt with the reason `CHECK` (every row kept) before that, and
    version-7 to version-10 rows; a version-5 store gets `order_events`
    rebuilt likewise before that, and version-6 to version-10 rows; a
    version-4 store gets the journal tables and version-5 to version-10
    rows; a version-3 store gets that plus `corporate_actions` rebuilt with
    the version-4 columns (every row kept) and a version-4 row; a
    version-2 store gets all of that plus the registry tables and a
    version-3 row. Nothing else changes (module docstring, "Schema
    versions").

    On a read-only connection no DDL runs: a version-43 store serves its existing
    reads, with no exposure table or `n_exposure`; a version-40, 39 or 38 (every read;
    no `not_computable` verdict can exist at 40) store passes, as does a
    version-37 (every read; `paper_plans`'s two version-38 columns read as
    NULL through `journal`), 36 and
    35 (every read; the break readers return no event), 34
    (every read but `mergers`, missing there), 33 (every read; the short reasons
    only widen a `CHECK`), 32 (every read; the
    `cost_level_kind` column is missing and the backtest page falls back to
    `base`/`ladder`), 31 (every read; no `pending_unresolved` event can exist
    there), 30 (every read but
    `successor_chains`, missing there), 29 (every read but `openfigi_types`
    and `successor_chains`), 28, 27 (every read but
    `symbol_changes`, missing there), 26, 25 (every read; the
    provenance `CHECK` only widens), 24 (every read
    but the two version-25 columns `adjustments.broker_activity_id` and
    `paper_windows.activities_seen_json`), 23 (every read but
    `borrow_status`, missing there), 22 (every read but
    `rates`, missing there), 21, 20 (every read but
    `filing_events`, missing there), 19, 18 (every read but
    `journal.alerts_for`, which only a writer calls) or 17 store passes, and a
    version-16 store serves fact, registry and lab reads while every journal
    read raises `SchemaVersionError` (`store.journal.require_journal`, naming
    the fix); 15 (every read but
    the lab tables, which `lab_schema.require_lab` reports as
    `LabNotInitialised`), 14 (every read but
    the version-15 columns and period rows), 13 (every read but
    `trial_rebalance_counts`), 12, 11, 10, 9, 8, 7,
    6 or 5 store passes (a version-12 store serves every read but
    `trial_rebalances`'s six `PROFITABILITY_REBALANCE_COLUMNS`; a version-11
    store serves every read but the research tables, which `require_research`
    reports as `ResearchNotInitialised`, and `trial_results.n_research`; a
    version-9 store serves every read but `statement_facts`, missing there
    as a pre-journal store's journal tables are; a version-8 store serves
    every read but `overrides`, which needs `client_order_id`), and so does
    a version-4 store (fact and registry reads work; the journal tables are
    absent, which `store.journal` reports); a version-2 or uninitialised
    store raises `RegistryNotInitialised`, and a version-3 store raises
    `SchemaVersionError`.

    Raises `SchemaVersionError` if the store records any other version:
    this module has no migration from it, so operating on a store shaped
    for a different version would silently corrupt or misinterpret it.
    """
    configure_connection(conn)
    if _is_read_only(conn):
        _check_read_only(conn)
        forget_column_types(conn)
        return
    max_version = _max_version(conn)
    pre_identity = (_PRE_REGISTRY_VERSION, _PRE_ACTION_IDENTITY_VERSION)
    migratable = (
        *pre_identity,
        _PRE_JOURNAL_VERSION,
        _PRE_ORDER_EVENT_REASON_VERSION,
        _PRE_DECISION_REASON_VERSION,
        _PRE_ACCEPT_REJECTIONS_VERSION,
        _PRE_SETTLE_ORDER_VERSION,
        _PRE_STATEMENT_FACTS_VERSION,
        _PRE_RETRACTION_VERSION,
        _PRE_RESEARCH_VERSION,
        _PRE_PROFITABILITY_VERSION,
        _PRE_REBALANCE_COUNTS_VERSION,
        _PRE_PERIOD_KEYS_VERSION,
        _PRE_LAB_VERSION,
        _PRE_EXPANSION_SEAMS_VERSION,
        _PRE_RELEASE_VERSION,
        _PRE_ALERT_BOOKS_VERSION,
        _PRE_SHAKEDOWN_VERSION,
        _PRE_FILING_EVENTS_VERSION,
        _PRE_OPERATIONS_BOOK_VERSION,
        _PRE_RATES_VERSION,
        _PRE_BORROW_STATUS_VERSION,
        _PRE_FILING_NAME_VERSION,
        _PRE_FEE_ACTIVITIES_VERSION,
        _PRE_CASH_IN_LIEU_VERSION,
        _PRE_SYMBOL_CHANGES_VERSION,
        _PRE_SKIP_REASONS_VERSION,
        _PRE_OPENFIGI_TYPES_VERSION,
        _PRE_SUCCESSOR_CHAINS_VERSION,
        _PRE_PENDING_UNRESOLVED_VERSION,
        _PRE_COST_LEVEL_KIND_VERSION,
        _PRE_SHORT_REASONS_VERSION,
        _PRE_MERGERS_VERSION,
        _PRE_MERGER_RECEIPT_VERSION,
        _PRE_BREAKS_VERSION,
        _PRE_ASSETS_INTERSECTION_VERSION,
        _PRE_SPINOFF_ALLOCATIONS_VERSION,
        _PRE_SEC_FORMS_VERSION,
        _PRE_NOT_COMPUTABLE_VERSION,
        _PRE_SNAPSHOT_SIGHTINGS_VERSION,
        _PRE_DELISTING_REASONS_VERSION,
        _PRE_RESEARCH_EXPOSURES_VERSION,
        _PRE_FILING_INDEX_VERSION,
        _PRE_LIST_POSITION_VERSION,
        _PRE_RESUME_BOOK_VERSION,
        _PRE_ISSUER_CLASS_VERSION,
        _PRE_RETRACTED_ROWS_VERSION,
        _PRE_RETRACTED_MASTER_VERSION,
        _PRE_UNDERIVED_CHECKS_VERSION,
        _PRE_WORK_UNITS_VERSION,
    )
    if max_version not in (None, *migratable, CURRENT_SCHEMA_VERSION):
        raise SchemaVersionError(
            f"store schema_version is {max_version}, this code expects {CURRENT_SCHEMA_VERSION}"
        )
    if max_version is not None and max_version < CURRENT_SCHEMA_VERSION and not _ALLOW_MIGRATION:
        raise SchemaMigrationRequiredError(
            f"store schema_version is {max_version}, this code expects {CURRENT_SCHEMA_VERSION}; "
            "run `tradepartner ingest` to back up and migrate the store"
        )
    with atomic(conn):
        if max_version in pre_identity:
            _migrate_action_identity(conn)
        if max_version == _PRE_ORDER_EVENT_REASON_VERSION:
            _migrate_order_event_reasons(conn)
        if max_version in (_PRE_ORDER_EVENT_REASON_VERSION, _PRE_DECISION_REASON_VERSION):
            _migrate_decision_reasons(conn)
        if max_version in (
            _PRE_ORDER_EVENT_REASON_VERSION,
            _PRE_DECISION_REASON_VERSION,
            _PRE_ACCEPT_REJECTIONS_VERSION,
        ):
            _migrate_resume_flags(conn)
        if max_version in (
            _PRE_ORDER_EVENT_REASON_VERSION,
            _PRE_DECISION_REASON_VERSION,
            _PRE_ACCEPT_REJECTIONS_VERSION,
            _PRE_SETTLE_ORDER_VERSION,
        ):
            _migrate_settle_order(conn)
        journal_before_14 = range(_PRE_JOURNAL_VERSION + 1, _PRE_REBALANCE_COUNTS_VERSION + 1)
        if max_version in journal_before_14:
            _migrate_signal_reasons(conn)
        for ddl in (
            _TABLE_DDL
            + _REGISTRY_TABLE_DDL
            + _JOURNAL_TABLE_DDL
            + _STATEMENT_FACTS_TABLE_DDL
            + _MASTER_UNDERIVED_TABLE_DDL
            + _RESEARCH_TABLE_DDL
            + _REBALANCE_COUNTS_TABLE_DDL
            + _FILING_EVENTS_TABLE_DDL
            + _SEC_FORMS_TABLE_DDL
            + _RATES_TABLE_DDL
            + _BORROW_STATUS_TABLE_DDL
            + _SYMBOL_CHANGES_TABLE_DDL
            + _OPENFIGI_TYPES_TABLE_DDL
            + _SUCCESSOR_CHAINS_TABLE_DDL
            + _MERGERS_TABLE_DDL
            + _BREAKS_TABLE_DDL
            + _SPINOFF_ALLOCATIONS_TABLE_DDL
            + _SNAPSHOT_SIGHTINGS_TABLE_DDL
            + _DELISTING_REASONS_TABLE_DDL
            + _FILING_INDEX_TABLE_DDL
            + _RETRACTED_ROWS_TABLE_DDL
            + _UNDERIVED_CHECKS_TABLE_DDL
            + _WORK_UNITS_TABLE_DDL
        ):
            conn.execute(ddl)
        _migrate_retracted(conn)
        if max_version == _PRE_RETRACTED_MASTER_VERSION:
            _migrate_retracted_rows_check(conn)
        _migrate_filing_name(conn)
        _migrate_n_research(conn)
        _migrate_n_exposure(conn)
        _migrate_list_position(conn)
        _migrate_resume_book(conn)
        _migrate_issuer_class(conn)
        _migrate_profitability_rebalance_counts(conn)
        _migrate_assets_intersection(conn)
        _relax_no_history_count(conn)
        if max_version is not None and max_version <= _PRE_REBALANCE_COUNTS_VERSION:
            _migrate_rebalance_counts(conn)
        _migrate_period_columns(conn)
        if max_version is not None and max_version <= _PRE_PERIOD_KEYS_VERSION:
            _migrate_period_metrics(conn)
        _migrate_cost_level_kind(conn)
        forget_column_types(conn)
        if max_version is not None and max_version <= _PRE_LAB_VERSION:
            _migrate_lab(conn)
        if max_version is not None and max_version <= _PRE_EXPANSION_SEAMS_VERSION:
            _migrate_expansion_seams(conn)
        if max_version is None or max_version <= _PRE_RELEASE_VERSION:
            _migrate_release_kinds(conn)
        if max_version is not None and max_version <= _PRE_ALERT_BOOKS_VERSION:
            _migrate_alert_books(conn)
        if max_version is None or max_version <= _PRE_SHAKEDOWN_VERSION:
            _migrate_shakedown_kinds(conn)
        if max_version is None or max_version <= _PRE_OPERATIONS_BOOK_VERSION:
            _migrate_operations_kinds(conn)
        if max_version is None or max_version <= _PRE_FEE_ACTIVITIES_VERSION:
            _migrate_fee_activities(conn)
        if max_version is None or max_version <= _PRE_CASH_IN_LIEU_VERSION:
            _migrate_cash_in_lieu_kind(conn)
        if max_version is None or max_version <= _PRE_MERGER_RECEIPT_VERSION:
            _migrate_merger_receipt_kind(conn)
        if max_version is not None and max_version <= _PRE_SHORT_REASONS_VERSION:
            _refuse_stray_short_reasons(conn)
        if max_version is None or max_version <= _PRE_SKIP_REASONS_VERSION:
            _migrate_skip_reasons(conn)
        if max_version is not None and _PRE_SKIP_REASONS_VERSION < max_version <= (
            _PRE_PENDING_UNRESOLVED_VERSION
        ):
            _migrate_pending_unresolved(conn)
        if max_version is not None and max_version <= _PRE_SHORT_REASONS_VERSION:
            _migrate_short_reasons(conn)
        if max_version is not None and max_version <= _PRE_BREAKS_VERSION:
            _migrate_breaks(conn)
        if max_version is not None and max_version <= _PRE_NOT_COMPUTABLE_VERSION:
            _migrate_not_computable(conn)
        if max_version != CURRENT_SCHEMA_VERSION:
            first_new = CURRENT_SCHEMA_VERSION if max_version is None else max_version + 1
            applied_at = utc_now()
            for version in range(first_new, CURRENT_SCHEMA_VERSION + 1):
                conn.execute(
                    "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                    [version, applied_at],
                )
