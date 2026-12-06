#!/usr/bin/env bash
# Run the desk routine (docs/runbooks/desk.md) for one book: pack -> analyst -> skeptic -> dry run.
# Stops at the dry run unless --send is given. Order checks are the deterministic rules in
# `picks run`, never these agents. No secrets are read or passed here; the data keys stay in .env,
# which only the tradepartner CLI loads.
#
# Usage: DESK_MODEL=<full model id> scripts/desk_run.sh --book slow|fast --date YYYY-MM-DD [--send [--unattended]]
set -euo pipefail

BOOK="" DATE="" SEND=0 UNATTENDED=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --book) BOOK="${2:-}"; shift 2 ;;
    --date) DATE="${2:-}"; shift 2 ;;
    --send) SEND=1; shift ;;
    --unattended) UNATTENDED=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ "$BOOK" == "slow" || "$BOOK" == "fast" ]] || { echo "--book must be slow or fast" >&2; exit 2; }
[[ "$DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "--date must be YYYY-MM-DD (the list date)" >&2; exit 2; }
[[ "$UNATTENDED" -eq 0 || "$SEND" -eq 1 ]] || { echo "--unattended only applies with --send" >&2; exit 2; }
# #3940: a failed or refused run (any non-zero exit from here on, `picks run` included) raises one
# alert through the store and the alert channels, beside the heartbeat. Never changes the exit code.
alert_failed() {
  [[ "$1" -ne 0 ]] || return 0
  # from the repo the script lives in, so the CLI reads the right .env and store
  (cd "$(dirname "${BASH_SOURCE[0]}")/.." && uv run tradepartner discovery alert desk --book "$BOOK" \
    --message "desk run ${RUN_ID:-for list $DATE} exited $1; read the job's log${ARCH:+ and $ARCH}" >&2) \
    || echo "desk: the failure alert could not be delivered" >&2
}
trap 'rc=$?; trap - EXIT; alert_failed "$rc"; exit "$rc"' EXIT
# (an explicit test, not ${DESK_MODEL:?}: that expansion error leaves $? 0 in the EXIT trap)
[[ -n "${DESK_MODEL:-}" ]] || { echo "set DESK_MODEL to the full model id (it goes in the pick file model line)" >&2; exit 1; }
MAX_NAMES="${DESK_MAX_NAMES:-20}"
# Minimum draft size: 15 for the slow book (a smaller draft is an incomplete analyst run); the fast
# book's thin-data days honestly produce 1-3 names, so its default is 3.
if [[ "$BOOK" == "fast" ]]; then MIN_NAMES="${DESK_MIN_NAMES:-3}"; else MIN_NAMES="${DESK_MIN_NAMES:-15}"; fi
WEIGHT="${DESK_WEIGHT:-0.05}"
BUDGET="${DESK_BUDGET_USD:-15}"

# Everything below is unverified end to end: the claude flags were read from `claude --help`
# (-p, --agent, --model, --permission-mode dontAsk, --allowedTools, --max-budget-usd,
# --no-session-persistence, --output-format stream-json --verbose), but no headless run has been made. Check one
# manually first (runbook, "First run").
command -v claude >/dev/null || { echo "claude CLI not found" >&2; exit 1; }

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
uv run tradepartner picks pack --help >/dev/null 2>&1 || { echo "tradepartner picks is not on this branch yet" >&2; exit 1; }
# The book's records folder (PR #3775: slow data/picks, fast data/picks/fast), next to the pick records.
if [[ "$BOOK" == "fast" ]]; then REC="${DESK_PICKS_DIR:-data/picks}/fast"; else REC="${DESK_PICKS_DIR:-data/picks}"; fi
RUN_ID="desk-${BOOK}-${DATE}-$(date -u +%H%M%S)"
# Look-ahead guard: analyst commands fetch live data, so only the latest list date is allowed.
python3 -I - "$DATE" <<'PY' || { echo "--date must be today or at most 4 days ago (live fetches have no as-of)" >&2; exit 1; }
import sys, datetime as d
x = d.date.fromisoformat(sys.argv[1]); t = d.datetime.now(d.timezone.utc).date()
sys.exit(0 if 0 <= (t - x).days <= 4 else 1)
PY
WORK="$REC/drafts"
JOURNAL_DIR="$REC/journal"
FILES="$REC/files"
mkdir -p "$WORK" "$JOURNAL_DIR" "$FILES"
P="$DATE.$RUN_ID"   # every attempt keeps its own files; nothing is overwritten
PACK="$WORK/$P.pack.csv"; DRAFT="$WORK/$P.draft.csv"; FINAL="$FILES/$P.csv"
UNTRADED="$WORK/$P.untraded.csv"
JOURNAL="$JOURNAL_DIR/$P.md"
# Decision archive (#3832): one folder per run, created once (refuses if it exists), sealed on exit
# with a manifest of sha256s. Holds the transcripts, every file the agents Read, and no secrets.
ARCH="$REC/archive/$RUN_ID"
ARCHIVE=(uv run python -m tradepartner.picks.archive)
"${ARCHIVE[@]}" begin "$ARCH" || exit 1
AGENTS_JSON=""
seal_archive() {
  local rc=$? spec
  trap - EXIT
  spec="$(python3 -I - "$BOOK" "$DATE" "$RUN_ID" "$DESK_MODEL" "${AP:-}" "${SP:-}" "${CUTOFF:-}" "$PACK" "${PACK%.csv}.md" "$WORK/$P.analyst-notes.md" "$DRAFT" "$WORK/$P.skeptic-out.md" "$WORK/$P.skeptic.csv" "$FINAL" "$JOURNAL" .claude/agents/desk-analyst.md .claude/agents/desk-skeptic.md "$UNTRADED" "${PACK%.csv}.memory.md" <<'PY'
import json, os, sys
b, d, rid, model, ap, sp, cutoff, pack, packmd, notes, draft, sout, skep, final, jr, ap_f, sp_f, untraded, memory = sys.argv[1:]
meta = {"run_id": rid, "book": b, "list_date": d, "model": model, "as_of": d, "cutoff": cutoff,
        "prompt_versions": {"analyst": ap, "skeptic": sp}}
files = {"pack": pack, "pack_md": packmd, "analyst_notes": notes, "draft": draft, "skeptic_out": sout,
         "skeptic": skep, "final": final, "journal": jr, "analyst_prompt": ap_f, "skeptic_prompt": sp_f,
         "untraded": untraded}
if os.path.isfile(memory):  # written by the pack only when the research-findings section is on
    meta["memory_path"] = memory
print(json.dumps({"meta": meta, "files": files}))
PY
)" || spec=""
  if [[ -z "$spec" ]] || ! printf '%s' "$spec" | "${ARCHIVE[@]}" seal "$ARCH" "$ROOT" "exit $rc" >&2; then
    echo "archive: could not seal $ARCH; the run fails (an unsealed archive is not a record)" >&2
    [[ "$rc" -ne 0 ]] || rc=1   # keep an earlier failure status; a clean run becomes a failure
  fi
  alert_failed "$rc"
  exit "$rc"
}
trap seal_archive EXIT
[[ ! -e "$JOURNAL" ]] || { echo "journal $JOURNAL exists; it is append-only, one file per run. Stop and read it." >&2; exit 1; }

BOOKFLAG=()
# Capture first: `... | grep -q` exits at the first match, uv gets SIGPIPE and pipefail fails the test.
PACKHELP="$(uv run tradepartner picks pack --help 2>&1 || true)"
if [[ "$PACKHELP" == *"--book"* ]]; then BOOKFLAG=(--book "$BOOK"); fi
if [[ "$BOOK" == "fast" && ${#BOOKFLAG[@]} -eq 0 ]]; then
  echo "the fast book needs the multi-book picks commands (--book, PR #3775); not on this branch" >&2; exit 1
fi

AP=$(grep -m1 '^prompt_version:' .claude/agents/desk-analyst.md | sed 's/^prompt_version: *\([^ ]*\).*/\1/')
SP=$(grep -m1 '^prompt_version:' .claude/agents/desk-skeptic.md | sed 's/^prompt_version: *\([^ ]*\).*/\1/')
VERSION="${AP}+${SP}"

# The agents read untrusted filing text. Whatever the tool rules did or did not hold, refuse to
# go on if either run changed any tracked file or left a new file outside the desk folders.
# GNU stat first: on macOS `stat -c` fails with nothing on stdout, then BSD `stat -f %m` runs.
# (On Linux the BSD form would print filesystem stats, so it must never run first.)
mtime_of() { stat -c %Y "$1" 2>/dev/null || stat -f %m "$1"; }
check_tree() {
  local dirty
  dirty="$(git status --porcelain --untracked-files=all | grep -v -E " \"?$REC/(drafts|journal|files|archive)/" || true)"
  # git status cannot see ignored files (.venv, .env): look for anything newer than the marker.
  local newer
  [[ -f "$MARK" && "$(mtime_of "$MARK")" == "$MARK_MTIME" ]] || { echo "marker file changed; stop" >&2; exit 1; }
  local targets=() t
  for t in .venv src scripts config .claude .env*; do [[ -e "$t" ]] && targets+=("$t"); done
  newer="$(find "${targets[@]}" -type f \( -newer "$MARK" -o -cnewer "$MARK" \) ! -name '*.pyc')"
  newer="$(printf '%s\n' "$newer" | sed -n 1,5p)"
  [[ -z "$newer" ]] || { echo "files changed during $1 (incl. ignored ones); stop and read:" >&2; echo "$newer" >&2; exit 1; }
  [[ -z "$dirty" ]] || { echo "tree changed outside the desk folders after $1; stop and read:" >&2; echo "$dirty" >&2; exit 1; }
}

# The pack reads the store as of min(now, 23:59:59 UTC of the list date) (pack_cmd._t); the archive stamps the store as of that.
CUTOFF="$(python3 -I - "$DATE" <<'PY'
import sys, datetime as d
end = d.datetime.combine(d.date.fromisoformat(sys.argv[1]), d.time(23, 59, 59), tzinfo=d.timezone.utc)
print(min(d.datetime.now(d.timezone.utc), end).isoformat())
PY
)"
echo "1/4 pack"
uv run tradepartner picks pack "${BOOKFLAG[@]}" --as-of "$DATE" --out "$PACK"

# #3991: the pack can succeed and still be unusable: its prices older than the list date's own
# session (today's bar is not stored yet, because of the ingest settle delay), or nothing eligible.
# Read both values from the summary and stop here, through the EXIT trap (alert + sealed archive),
# the same path as the under-minimum stop below. One line on stderr, no agent runs.
PACK_STOP="$(uv run python - "$DATE" "${PACK%.csv}.md" <<'PY'
import re, sys
from datetime import date
from tradepartner.calendar import is_session, previous_session

list_date = date.fromisoformat(sys.argv[1])
text = open(sys.argv[2], encoding="utf-8").read()
session = list_date if is_session(list_date) else previous_session(list_date)
price = re.search(r"^- latest price session: (\d{4}-\d{2}-\d{2})$", text, re.M)
universe = re.search(r"^## Universe: (\d+) eligible securities$", text, re.M)
problems = []
if price is None:
    problems.append("pack summary has no latest price session")
elif date.fromisoformat(price.group(1)) < session:
    problems.append(
        f"pack's latest price session {price.group(1)} is older than the list date's session {session}"
    )
if universe is None:
    problems.append("pack summary has no eligible-securities count")
elif int(universe.group(1)) == 0:
    problems.append("pack has 0 eligible securities")
if problems:
    print("; ".join(problems))
PY
)"
if [[ -n "$PACK_STOP" ]]; then
  echo "desk: $PACK_STOP; stop before any agent (runbook: when a step fails)" >&2
  exit 1
fi

BRIEF="Book: $BOOK. List date: $DATE. Run id: $RUN_ID. Model id for the model: line: $DESK_MODEL. Name cap: $MAX_NAMES. Equal weight per name: $WEIGHT. Pack CSV: $PACK (summary beside it, .md). Journal folder: $JOURNAL_DIR."

# --restricted ignores the project settings files (whose allow rules would widen Bash) and
# --tools names the only built-ins; deny rules are re-added here because the file's are ignored.
DENY='{"permissions":{"deny":["Read(./.env*)","Read(**/.env*)","Bash(cat:*)","Bash(head:*)","Bash(ls:*)","Bash(git:*)","Bash(*--out*)","Bash(*;*)","Bash(*&&*)","Bash(*|*)","Bash(*>*)","Bash(*$(*)","Bash(*`*)"]}}'
# --restricted also skips .claude/agents, so pass the two desk agents explicitly (file outside the repo).
AGENTS_JSON="$(mktemp "${TMPDIR:-/tmp}/desk-agents.XXXXXX")"
uv run python scripts/desk_agents_json.py "$AGENTS_JSON" .claude/agents/desk-analyst.md .claude/agents/desk-skeptic.md
CLAUDE=(claude -p --model "$DESK_MODEL" --permission-mode dontAsk --no-session-persistence
  --restricted --strict-mcp-config --tools Read Grep Glob Write Bash --settings "$DENY"
  --agents "$AGENTS_JSON"
  --output-format stream-json --verbose --max-budget-usd "$BUDGET")

# Read, Grep and Glob: docs, this run's pack and draft, and earlier journals.
READ_RULES="$("${ARCHIVE[@]}" read-rules "$ROOT" "$REC" "$PACK")"

# File writes are governed by Edit rules; an absolute path needs the "//" prefix (verified 2026-12-03).
if [[ "$DRAFT" == /* ]]; then DRAFT_ABS="$DRAFT"; else DRAFT_ABS="$PWD/$DRAFT"; fi

echo "2/4 analyst"
MARK="$(mktemp "${TMPDIR:-/tmp}/desk-mark.XXXXXX")"   # outside the repo, mtime pinned below
MARK_MTIME="$(mtime_of "$MARK")"
"${CLAUDE[@]}" --agent desk-analyst \
  --allowedTools "$READ_RULES Edit(/$DRAFT_ABS) Bash(uv run tradepartner picks pack:*) Bash(uv run tradepartner analyst:*)" \
  -- "$BRIEF Draft path: $DRAFT. prompt_version line: $AP." \
  | tee "$ARCH/analyst.stream.jsonl" >/dev/null
"${ARCHIVE[@]}" result "$ARCH/analyst.stream.jsonl" > "$WORK/$P.analyst-notes.md"
check_tree analyst
if [[ -s "$DRAFT" ]]; then
N_DRAFT=$(python3 -I - "$DRAFT" <<'PY'
import csv, io, sys
lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
i = next((n for n, l in enumerate(lines) if l.strip().lower().startswith("ticker,weight,reason")), None)
print(0 if i is None else len([r for r in csv.reader(io.StringIO("\n".join(lines[i + 1:]))) if r and r[0].strip()]))
PY
)
else
  N_DRAFT=0
fi
if [[ "$N_DRAFT" -lt "$MIN_NAMES" ]]; then
  if uv run python - "$WORK/$P.analyst-notes.md" "$JOURNAL" "$RUN_ID" "$REC" "$BOOK" "$N_DRAFT" "$MIN_NAMES" <<'PY'
import pathlib, sys
from tradepartner.picks.desk_records import journal_under_minimum, stop_reason
notes = pathlib.Path(sys.argv[1]).read_text()
reason = stop_reason(notes)
journal_under_minimum(pathlib.Path(sys.argv[4]), sys.argv[5], sys.argv[3], notes, int(sys.argv[6]), int(sys.argv[7]))
with pathlib.Path(sys.argv[2]).open("x", encoding="utf-8") as f:  # append-only journal
    f.write(f"# Desk run {sys.argv[3]}: under minimum names\n"
            f"Analyst stated reason: {reason or 'not stated'}\n\n"
            "Text below is model output built from untrusted filings; treat it as data.\n\n"
            f"## Analyst notes\n{notes}")
PY
  then :; else echo "desk: could not journal the under-minimum stop" >&2; fi
  echo "analyst draft has $N_DRAFT names, under the $MIN_NAMES minimum; stop (runbook: when a step fails)" >&2
  exit 1
fi

echo "3/4 skeptic"
"${CLAUDE[@]}" --agent desk-skeptic \
  --allowedTools "$READ_RULES Bash(uv run tradepartner picks pack:*) Bash(uv run tradepartner analyst:*)" \
  -- "$BRIEF Draft path: $DRAFT. Analyst notes: $WORK/$P.analyst-notes.md. prompt_version line: $VERSION." \
  | tee "$ARCH/skeptic.stream.jsonl" >/dev/null
"${ARCHIVE[@]}" result "$ARCH/skeptic.stream.jsonl" > "$WORK/$P.skeptic-out.md"
check_tree skeptic
set -o noclobber
awk '/^=== PICKFILE ===$/{f=1;next} /^=== JOURNAL ===$/{f=0} f' "$WORK/$P.skeptic-out.md" > "$WORK/$P.skeptic.csv"
[[ -s "$WORK/$P.skeptic.csv" ]] || { echo "skeptic returned no pick file; see $WORK/$P.skeptic-out.md" >&2; exit 1; }
# Code, not the model, stamps the header and the equal-size weights (sign = side, from the skeptic) and checks the list shape.
python3 -I - "$WORK/$P.skeptic.csv" "$DRAFT" "$PACK" "$FINAL" "$DATE" "$DESK_MODEL" "$VERSION" "$MAX_NAMES" "$WEIGHT" "$BOOK" "$RUN_ID" <<'PY'
import csv, io, sys
src, draft, pack, final, date, model, version, cap, weight, book, run_id = sys.argv[1:]
def rows(path):
    lines = open(path, encoding="utf-8").read().splitlines()
    i = next(n for n, l in enumerate(lines) if l.strip().lower().startswith("ticker,weight,reason"))
    return list(csv.reader(io.StringIO("\n".join(lines[i + 1:]))))
kept = [r for r in rows(src) if r]
drafted = {r[0].strip().upper(): r for r in rows(draft) if r}
dlines = open(draft, encoding="utf-8").read().splitlines()
dhead = next(l for l in dlines if l.strip().lower().startswith("ticker,weight,reason")).strip().lower()
packed = {r["ticker"].strip().upper() for r in csv.DictReader(open(pack, encoding="utf-8"))}
tick = [r[0].strip().upper() for r in kept]
bad = []
if len(set(tick)) != len(tick): bad.append("duplicate ticker")
def side(r):
    try:
        v = float(r[1])
        return 0 if v != v or v == 0 else (-1 if v < 0 else 1)
    except (ValueError, IndexError): return 0
if any(side(r) == 0 for r in kept): bad.append("unreadable weight")
if book == "slow" and any(side(r) < 0 for r in kept): bad.append("short in the long-only slow book")
if len(tick) > int(cap): bad.append(f"{len(tick)} names over cap {cap}")
bad += [f"{t}: not in the analyst draft (skeptic may not add)" for t in tick if t not in drafted]
bad += [f"{t}: not in the pack" for t in tick if t not in packed]
if bad:
    print("desk check failed: " + "; ".join(bad), file=sys.stderr); sys.exit(1)
# Records only (#3844): the draft's forecast rides on the final only when every kept row states a
# clean one (probability 0-1, horizon 1-60 sessions, comparison SPY) in exactly six columns;
# otherwise the final is the plain three-column list, so a forecast can never refuse the orders.
def forecast(r):
    if dhead != "ticker,weight,reason,probability,horizon,comparison" or len(r) != 6: return None
    try:
        p, h = float(r[3]), int(r[4].strip())
    except ValueError: return None
    if not (0.0 <= p <= 1.0) or not (1 <= h <= 60) or r[5].strip() != "SPY": return None  # LedgerConfig.max_horizon_sessions; test pins it
    return [r[3].strip(), str(h), "SPY"]
fc = {t: forecast(drafted[t]) for t in tick}
# a forecast is the analyst's for the drafted side: a side the skeptic flipped drops them all
flipped = [r[0].strip().upper() for r in kept if side(r) != side(drafted[r[0].strip().upper()])]
attach = bool(fc) and all(v is not None for v in fc.values()) and not flipped
if not attach: print("desk: kept picks' forecasts not attached to the final (missing, invalid or side flipped)", file=sys.stderr)
out = io.StringIO(); w = csv.writer(out, lineterminator="\n")
w.writerow(["ticker", "weight", "reason"] + (["probability", "horizon", "comparison"] if attach else []))
for r in kept: # the reason is the analyst's, by ticker; the skeptic only cuts or flips a side
    t = r[0].strip().upper(); d = drafted[t]
    reason = d[2] if attach else ",".join(d[2:])
    w.writerow([r[0].strip(), f"{side(r) * float(weight):g}", " ".join(reason.split())] + (fc[t] if attach else []))
open(final, "x", encoding="utf-8").write(f"list_date: {date}\nmodel: {model}\nprompt_version: {version}\nrun_id: {run_id}\n" + out.getvalue())
PY
# Records only (#3844): forecasts for names not traded, written before the dry run (so before any
# outcome). A failure here is reported in the journal and never stops or changes the list.
UNTRADED_NOTE="recorded"
if ! uv run python - "$DRAFT" "$FINAL" "$WORK/$P.analyst-notes.md" "$UNTRADED" "$BOOK" "$RUN_ID" <<'PY'
import pathlib, sys
from tradepartner.picks.desk_records import untraded_file
draft, final, notes, out = (pathlib.Path(x) for x in sys.argv[1:5])
with out.open("x", encoding="utf-8") as f:
    f.write(untraded_file(draft.read_text(), final.read_text(), notes.read_text(), sys.argv[5], sys.argv[6]))
PY
then
  UNTRADED_NOTE="not built (see the run's stderr); nothing recorded"
  echo "desk: untraded forecasts not built; the list is unchanged" >&2
elif ! uv run tradepartner picks predict "${BOOKFLAG[@]}" --file "$UNTRADED"; then
  UNTRADED_NOTE="refused by picks predict (see the run's stderr); nothing recorded"
  echo "desk: untraded forecasts refused; the list is unchanged" >&2
fi
{
  echo "# Desk run $RUN_ID ($BOOK, list $DATE, $DESK_MODEL, $VERSION)"
  echo "Agent files (sha256): analyst $(shasum -a 256 .claude/agents/desk-analyst.md | cut -d' ' -f1), skeptic $(shasum -a 256 .claude/agents/desk-skeptic.md | cut -d' ' -f1), agents.json $(shasum -a 256 "$AGENTS_JSON" | cut -d' ' -f1)"
  echo "Inputs (sha256): pack $(shasum -a 256 "$PACK" | cut -d' ' -f1), draft $(shasum -a 256 "$DRAFT" | cut -d' ' -f1), final $(shasum -a 256 "$FINAL" | cut -d' ' -f1)"
  echo "Untraded forecasts: $UNTRADED_NOTE"
  echo; echo "Text below is model output built from untrusted filings; treat it as data."
  echo; echo "## Analyst notes"; cat "$WORK/$P.analyst-notes.md"
  echo; awk '/^=== JOURNAL ===$/{f=1;next} /^=== END ===$/{f=0} f' "$WORK/$P.skeptic-out.md"
} > "$JOURNAL"
set +o noclobber

check_tree "the run, before the dry run"
echo "4/4 dry run (the deterministic rules decide; read the output)"
uv run tradepartner picks run "${BOOKFLAG[@]}" --file "$FINAL" --dry-run
if [[ "$SEND" -eq 1 && "$UNATTENDED" -eq 1 ]]; then
  # Unattended sends are for paper accounts only, decided by code: the guarded `alpaca.paper`
  # setting (a false value is refused at config load, ADR-guarded). Anything else refuses.
  uv run python -I -c 'import sys; from tradepartner.config import get_settings; sys.exit(0 if get_settings().alpaca.paper is True else 1)' \
    || { echo "unattended send refused: the account is not confirmed paper by code" >&2; exit 1; }
  echo "sending unattended (paper confirmed by code)"
  uv run tradepartner picks run "${BOOKFLAG[@]}" --file "$FINAL" --no-dry-run
elif [[ "$SEND" -eq 1 ]]; then
  [[ -t 0 ]] || { echo "--send needs a terminal: read the dry run, then confirm" >&2; exit 1; }
  read -r -p "Dry run read and clean? Type SEND to place orders: " ANS
  [[ "$ANS" == "SEND" ]] || { echo "not confirmed; stopped" >&2; exit 1; }
  echo "sending"
  uv run tradepartner picks run "${BOOKFLAG[@]}" --file "$FINAL" --no-dry-run
else
  echo "stopped at the dry run. To send: re-run the last command with --no-dry-run (runbook step 5)."
fi
