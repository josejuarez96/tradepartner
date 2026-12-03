#!/usr/bin/env bash
# Run the desk routine (docs/runbooks/desk.md) for one book: pack -> analyst -> skeptic -> dry run.
# Stops at the dry run unless --send is given. Order checks are the deterministic rules in
# `picks run`, never these agents. No secrets are read or passed here; the data keys stay in .env,
# which only the tradepartner CLI loads.
#
# Usage: DESK_MODEL=<full model id> scripts/desk_run.sh --book slow|fast --date YYYY-MM-DD [--send]
set -euo pipefail

BOOK="" DATE="" SEND=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --book) BOOK="${2:-}"; shift 2 ;;
    --date) DATE="${2:-}"; shift 2 ;;
    --send) SEND=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ "$BOOK" == "slow" || "$BOOK" == "fast" ]] || { echo "--book must be slow or fast" >&2; exit 2; }
[[ "$DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "--date must be YYYY-MM-DD (the list date)" >&2; exit 2; }
: "${DESK_MODEL:?set DESK_MODEL to the full model id (it goes in the pick file model line)}"
MAX_NAMES="${DESK_MAX_NAMES:-20}"
WEIGHT="${DESK_WEIGHT:-0.05}"
BUDGET="${DESK_BUDGET_USD:-15}"

# Everything below is unverified end to end: the claude flags were read from `claude --help`
# (-p, --agent, --model, --permission-mode dontAsk, --allowedTools, --max-budget-usd,
# --no-session-persistence, --output-format json), but no headless run has been made. Check one
# manually first (runbook, "First run").
command -v claude >/dev/null || { echo "claude CLI not found" >&2; exit 1; }
command -v jq >/dev/null || { echo "jq not found (needed to read claude's json output)" >&2; exit 1; }

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
uv run tradepartner picks pack --help >/dev/null 2>&1 || { echo "tradepartner picks is not on this branch yet" >&2; exit 1; }
PICKS_DIR="${DESK_PICKS_DIR:-data/picks}"   # the store's data folder, next to the pick records
RUN_ID="desk-${BOOK}-${DATE}-$(date -u +%H%M%S)"
WORK="$PICKS_DIR/drafts/$BOOK"
JOURNAL_DIR="$PICKS_DIR/journal/$BOOK"
FILES="$PICKS_DIR/files/$BOOK"
mkdir -p "$WORK" "$JOURNAL_DIR" "$FILES"
PACK="$WORK/$DATE.pack.csv"; DRAFT="$WORK/$DATE.draft.csv"; FINAL="$FILES/$DATE.csv"
JOURNAL="$JOURNAL_DIR/$DATE.md"
[[ ! -e "$JOURNAL" ]] || { echo "journal $JOURNAL exists; it is append-only, one file per run. Stop and read it." >&2; exit 1; }

BOOKFLAG=()
if uv run tradepartner picks pack --help 2>&1 | grep -q -- '--book'; then BOOKFLAG=(--book "$BOOK"); fi
if [[ "$BOOK" == "fast" && ${#BOOKFLAG[@]} -eq 0 ]]; then
  echo "the fast book needs the multi-book picks commands (--book); not on this branch" >&2; exit 1
fi

AP=$(grep -m1 '^prompt_version:' .claude/agents/desk-analyst.md | sed 's/^prompt_version: *\([^ ]*\).*/\1/')
SP=$(grep -m1 '^prompt_version:' .claude/agents/desk-skeptic.md | sed 's/^prompt_version: *\([^ ]*\).*/\1/')
VERSION="${AP}+${SP}"

echo "1/4 pack"
uv run tradepartner picks pack "${BOOKFLAG[@]}" --as-of "$DATE" --out "$PACK"

BRIEF="Book: $BOOK. List date: $DATE. Run id: $RUN_ID. Model id for the model: line: $DESK_MODEL. Name cap: $MAX_NAMES. Equal weight per name: $WEIGHT. Pack CSV: $PACK (summary beside it, .md). Journal folder: $JOURNAL_DIR."

CLAUDE=(claude -p --model "$DESK_MODEL" --permission-mode dontAsk --no-session-persistence
  --output-format json --max-budget-usd "$BUDGET")

echo "2/4 analyst"
"${CLAUDE[@]}" --agent desk-analyst \
  --allowedTools "Read Grep Glob Write($DRAFT) Bash(uv run tradepartner picks pack:*) Bash(uv run tradepartner analyst:*)" \
  "$BRIEF Draft path: $DRAFT. prompt_version line: $AP." \
  | jq -r '.result' > "$WORK/$DATE.analyst-notes.md"
[[ -s "$DRAFT" ]] || { echo "analyst wrote no draft at $DRAFT; stop (runbook: when a step fails)" >&2; exit 1; }

echo "3/4 skeptic"
"${CLAUDE[@]}" --agent desk-skeptic \
  --allowedTools "Read Grep Glob Bash(uv run tradepartner picks pack:*) Bash(uv run tradepartner analyst:*)" \
  "$BRIEF Draft path: $DRAFT. Analyst notes: $WORK/$DATE.analyst-notes.md. prompt_version line: $VERSION." \
  | jq -r '.result' > "$WORK/$DATE.skeptic-out.md"
set -o noclobber
awk '/^=== PICKFILE ===$/{f=1;next} /^=== JOURNAL ===$/{f=0} f' "$WORK/$DATE.skeptic-out.md" > "$FINAL"
{
  echo "# Desk run $RUN_ID ($BOOK, list $DATE, $DESK_MODEL, $VERSION)"
  echo; echo "## Analyst notes"; cat "$WORK/$DATE.analyst-notes.md"
  echo; awk '/^=== JOURNAL ===$/{f=1;next} /^=== END ===$/{f=0} f' "$WORK/$DATE.skeptic-out.md"
} > "$JOURNAL"
set +o noclobber
[[ -s "$FINAL" ]] || { echo "skeptic returned no pick file; see $WORK/$DATE.skeptic-out.md" >&2; exit 1; }

echo "4/4 dry run (the deterministic rules decide; read the output)"
uv run tradepartner picks run "${BOOKFLAG[@]}" --file "$FINAL" --dry-run
if [[ "$SEND" -eq 1 ]]; then
  echo "sending (--send given)"
  uv run tradepartner picks run "${BOOKFLAG[@]}" --file "$FINAL" --no-dry-run
else
  echo "stopped at the dry run. To send: re-run the last command with --no-dry-run (runbook step 6)."
fi
