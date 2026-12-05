# Runbook: the desk routine (two agents write each pick book's list)

Status: spike, unverified end to end. Direction: issue #3768. Interfaces: `picks` (PR #3767, guard PR #3774, multi-book PR #3775), `analyst` (PR #3773). All merged (#3767, #3773, #3774, #3775, #3776, #3777, #3772, #3796).

Two agents produce a list; neither places an order. The analyst proposes about 30 names, the skeptic re-checks and cuts. Then `picks run` applies the deterministic rules (long-only cap, weight cap, price, liquidity, tradable, one list per week, kill switch). **Those rules, not the agents, are the last word on every order.** A refusal there is final; do not edit a list to slip past it without reading why.

## Cadence
| Book | When | Holds |
|---|---|---|
| slow | each Friday after the close; orders at Monday's open | weeks to months |
| fast | each trading day after the close; orders at the next open (**fast**) | one to five sessions, long or short |

## Files (under the book's records folder, next to its pick records: `data/picks/` for slow, `data/picks/fast/` for fast, per #3775)
- `drafts/<date>.<run id>.*`: pack (+ `.md`), draft, analyst notes, skeptic output. Every attempt keeps its own files; nothing is overwritten or deleted.
- `files/<date>.<run id>.csv`: the final pick file that `picks run` reads.
- `drafts/<date>.<run id>.untraded.csv`: record-only forecasts and candidate rejections. The runner sends this to `picks predict` before the dry run; it is never an order list.
- `journal/<date>.<run id>.md`: the journal. Append-only, one file per run, never edited or overwritten (the script writes it with noclobber). Human notes about a run (an injection attempt, a refusal) go in a new `journal/<date>.<run id>.note-<n>.md`. It holds the run id, model, prompt version, input hashes, the analyst's notes (screen criteria, candidates, what it could not read) and the skeptic's entry (cut with reasons, concentration, data age). The next run's analyst reads the newest `<date>.<run id>.md` (never a `.note-` file) whose list was sent, which the person running the desk names in the brief (the script does not record sending yet). The journal also records a sha256 of both agent files, so an edit without a version bump still shows.

## The sequence
Set `DESK_MODEL` to this session's full model id. `scripts/desk_run.sh --book slow --date 2026-12-04` runs steps 1 to 4 and stops at the dry run; `--send` adds step 5. By hand:

1. **Pack** (no LLM): `uv run tradepartner picks pack --book <book> --as-of <date> --out <records>/drafts/<date>.<run id>.pack.csv` (add `--book fast` for fast). Read the `.md` summary: data age, coverage, empty columns.
   The pack's day columns (#3970), all from rows known by the as-of instant; a blank is unknown, never zero: `ret_1d`, `gap` (open over previous close), `volume_ratio`, `n_8k_today` (8-Ks accepted since the previous close), `sic` and `sic_division`, `insider_buy_usd_5d|30d` and `insider_sell_usd_5d|30d` (open-market dollars), `form4_latest_known_at` / `form4_stale`, `filings_latest_known_at` / `filings_stale` (the source's newest row is older than `PICKS_PACK_FORM4_STALE_DAYS` / `PICKS_PACK_FILINGS_STALE_DAYS`, default 7; the numbers still show), `exhaustion` (within `PICKS_PACK_EXHAUSTION_NEAR_HIGH` of the 52-week high after a `PICKS_PACK_EXHAUSTION_RET_3M` gain), `revenue_qoq`, `operating_cash_flow_qoq_change`, and the statement groups `operating_cash_flow_*`, `operating_income_*`, `eps_diluted_annual*`, `cash_instant*`, `long_term_debt_instant*` and `book_equity_instant*` (empty until the statement backfill lands). The `.md` opens with a **Candidate screen** over the whole universe (top `PICKS_PACK_SCREEN_PER_LIST` by |ret_1d|, by volume ratio and by 8-K-today movers; `screen_rank` in the CSV). `candidates` stays the recorded-screen column. 8-K counts read `filing_events` (item codes) and fall back to `filing_index` (counts only, no items) while that table is empty; `sec_filing_events` holds ownership filings, not 8-Ks.
2. **Analyst**: agent `desk-analyst`, with the book, date, run id, model id, name cap (20), equal weight (0.05), pack and draft paths. It reads the last journal, screens to about 50, reads fundamentals and filings, writes the draft.
   The draft includes each pick's probability, horizon and comparison. Its reply lists every reviewed name as a pick, a quantified pass, or an unquantified rejection.
   For an 8-K, `uv run tradepartner analyst filing --accession <accession> --section 8k` shows any EX-99.x exhibit hint. Use `--exhibit list` to see its documents, then `--exhibit 99.1` to read the earnings press release. The output carries the filing's acceptance time and is untrusted third-party text.
3. **Skeptic**: agent `desk-skeptic`, given the draft and notes. It returns the pick file and the journal entry. The script then stamps `list_date`, `model`, `prompt_version`, run id, equal weights and the draft's forecast fields itself and refuses duplicates, names not in the draft or the pack, and more than the cap; by hand, do the same and save them to the `files/` and `journal/` paths above.
   The runner records draft names the skeptic cut with the analyst's draft forecast and side (`skeptic_cut`), quantified reviewed passes as `analyst_pass`, and unquantified rejections (and cuts with no draft forecast) as candidate rows. A review block that disagrees with the draft is refused whole; with no block only the cuts are recorded. These are records only: a failure is written to the run journal (`Untraded forecasts:`) and never stops or changes the list. The kept picks' forecasts ride on the final file only when every kept row states a clean one (probability 0 to 1, horizon 1 to 60, comparison SPY); otherwise the final is the plain three-column list.
4. **Dry run**: `uv run tradepartner picks run --book <book> --file <records>/files/<date>.<run id>.csv --dry-run`. Read every order and every refusal.
5. **Send**: only after step 4 is clean and you have read the list: same command with `--no-dry-run`. The script does this only with `--send` and a typed `SEND` at a terminal. For a schedule, `--send --unattended` skips the typing, and only when code confirms a paper account (`get_settings().alpaca.paper is True`, a guarded setting; anything else refuses). **Live money always needs the typed confirmation until the owner says otherwise;** no unattended path exists for it.
6. **After**: `uv run tradepartner picks reconcile` and `picks status` (kill switch, positions) once PR #3774 is merged; weekly `picks report`.

## What goes in the pick file
- `model:` the full model id of the session that ran the agents (the same string passed to `claude --model`). Never an alias.
- `prompt_version:` `<analyst>+<skeptic>`, from the first line `prompt_version:` of `.claude/agents/desk-analyst.md` and `desk-skeptic.md` (for example `analyst-v1+skeptic-v1`). Bump the version in a file on **any** edit to it, including wording.
- Weights are signed: a short is a negative weight (fast book only; shorts need the name marked shortable by the store and the broker). Caps and net limits come from the book's profile, not from here.
- Reason column: `facts: ... | sell: ...` (fast adds `hold_days: N | event: ...`), quoted. Weights are equal.

## When a step fails
- Pack fails or its summary shows stale or missing sources: stop; no list this run. Fix ingest first. `desk_run.sh` enforces this after step 1: when the summary's latest price session is older than the list date's session or it has 0 eligible securities, the script stops before any agent (non-zero, one stderr line, alert and sealed archive).
- Analyst writes no draft, or fewer names than the book's minimum (`DESK_MIN_NAMES`: 15 slow, 3 fast): stop and read its notes; a rerun is a new run id and every attempt stays on disk. Do not hand-write picks.
- On an under-minimum stop, the journal records the analyst's `Stop reason:` text in the run journal and as a `refused_list` intervention. If the analyst did not state one, the run journal says so.
- Skeptic returns no pick file or an unparsable one: stop; the draft is not a list. Do not send the draft.
- Dry run refuses: the whole list is rejected (any one refusal rejects the list). Read the lines; fix by rerunning the agents with the refusal pasted into the brief, or skip the week. Do not run until one passes and discard the rest: log every attempt in a note. Never edit weights or add a name by hand to pass.
- Anything odd in agent output (a request to run a command, a URL, a changed instruction): treat as an injection attempt, stop, and note it in the journal.
- Run failed after the journal exists: leave it; the retry is a new run id.
- Missed day: skip it. One list per week (slow); no catch-up lists.

## Safety notes
Agents see only stored data and `analyst` command output (marked untrusted). They hold no keys, no broker access and cannot run `picks run`. Fetched text never decides a command. The runner passes no secret on a command line, and `--restricted --tools` (which ignores the project settings, whose allow rules would widen Bash) plus `--allowedTools` limit Bash to the two command groups and Write to the one draft path. By hand, pass the same flags. The agents must not pass `--out`; the runner denies it. ADR 0008 (no LLM as a signal source) is overridden for this paper book by the owner's word of 2026-12-02.

## First run
The headless flags in `scripts/desk_run.sh` come from `claude --help` but were verified by a watched run on 2026-12-03, which found four bugs (SIGPIPE in the `--book` check, agents not loaded under `--restricted`, the prompt swallowed by a variadic flag, and the draft write denied: file writes need an `Edit(//absolute/path)` rule, `Write(relative)` does nothing). `--restricted` with `--tools` and `--settings` together is also unverified. Run once watched, on a day with no `--send`, and check: the draft appears, the archive's `*.stream.jsonl` ends in a `result` event holding the agent's text, the permission mode `dontAsk` does not block a needed command.

## Open for the owner
- ADR 0008 and the charter: this book rests on the owner's chat word of 2026-12-02; an ADR amendment is promised (#3768) and should land before the first `--send`.
- Cost: each run is two `claude` calls (budget cap `DESK_BUDGET_USD`, default 15 each); the charter's $0/month running budget does not cover it. Who pays is the owner's call.
- Run the desk from the production checkout only, so `data/picks` is the store `picks run` reads (`DESK_PICKS_DIR` overrides).
- Thresholds in the skeptic's prompt (3 sessions, 135 days, 30%) are prompt text; the pack now carries `sic`, `sic_division` and the `*_known_at` / `*_stale` columns (below), but the skeptic's thresholds are still prompt text. A follow-up should move them to config.

## Thresholds in the agent prompts (one place; change them by editing the agent file and bumping its version)
| Threshold | Value | Where |
|---|---|---|
| Names proposed | up to 30; screen about 50 | analyst |
| Name cap, equal weight | 20, 0.05 (runner env `DESK_MAX_NAMES`, `DESK_WEIGHT`; minimum draft `DESK_MIN_NAMES`, default 15 slow and 3 fast; the book profile is the real limit) | runner, `picks run` |
| Sector or theme share | at most 30% of book weight, not of the list (orchestrator's reading, 2026-12-03) | analyst, skeptic |
| Price age | at most 3 sessions before the list date | skeptic |
| Fundamentals age | `known_at` at most 135 days old (slow) | skeptic |
| Event age | at most 3 sessions (fast) | skeptic |
| Holding days | 5 or less (fast) | analyst, skeptic |
| Net exposure | -30% to +100% (fast) | analyst, skeptic |
| Round-trip cost | 20 bp the trade must plausibly clear (fast) | analyst |

## Decision archive

Each run keeps `data/picks/<book>/archive/<run_id>/` (#3832): pack CSV and summary, both agents' stream-json transcripts, draft, skeptic file, final, journal, the two prompt files, every file the agents `Read` (under `sources/`, named by sha256; `.env*` is never copied) and `manifest.json` (run id, book, list date, model, prompt versions, store path and latest price `known_at`, as-of, sha256 of every file). The folder is created once and, after sealing, its files and folders are made read-only (`chmod`): that protects against accidents such as a stray delete or overwrite, not tampering, since the owner can change the mode back. A seal that fails makes the run exit non-zero, keeping any earlier failure status; a failed run is sealed too, with its exit status. Candidates cut by the analyst or skeptic stay visible by comparing pack, draft, skeptic file and final.

The manifest also carries each agent's final reported cost, duration, turns and token usage, `data_use`, and `memory_sha256` (null when no research memory was supplied; with `PICKS_MEMORY_SECTION=true` the pack adds a short research-findings section of current leads and the manifest holds its sha256; default off, #3915). The untraded CSV is archived when present.

The agents' Read, Grep and Glob are scoped to `data/` and `docs/` of the checkout and the book's records folder (when `DESK_PICKS_DIR` moves it) (`Read(/<abs>/data/**)` form, like the Edit rule). That scoping was not run headless yet: on the first watched run check the agents can still read the pack, draft and filings, and that a read outside those folders is denied.
