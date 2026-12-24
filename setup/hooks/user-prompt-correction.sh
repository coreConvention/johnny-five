#!/usr/bin/env bash
# user-prompt-correction.sh
# UserPromptSubmit hook. If the user's message contains a correction signal
# ("actually...", "no, that's wrong", "you already told me", etc.), auto-run
# memory_search against johnny-five and inject the top matches as
# additionalContext. Operationalises the "SEARCH ON CORRECTION" rule — stops
# the "you already told me this" failure pattern without depending on the model
# remembering to search.
#
# Design:
#   - Regex on the user prompt is cheap; only call docker exec on a match.
#   - Top-3 results, total content capped at 600 tokens via token_budget.
#   - Stderr suppressed; stdout must be a single valid JSON object (or empty
#     for no-op).
#   - Never blocks the user's message. Failures are silent.
#
# It also looks up memories once per session, with the text of the session's
# first message (issue #65). That message is the best description of the work
# in hand any hook gets to see: the session-start hook runs before it exists.
#   - Every later message costs one file test, done by bash itself, and no
#     call into the container.
#   - The engine is asked for the rows that best match the message. Session
#     checkpoints and loosely related rows are left out; at most 5 are shown.

set +e  # degrade gracefully; never block the user

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/j5-runtime.sh
source "$SCRIPT_DIR/lib/j5-runtime.sh"
j5_load_payload

# Parse prompt + cwd + session_id. Python is the portable JSON tool here.
parsed="$(j5_payload_fields prompt cwd session_id)"

if [ -z "$parsed" ]; then
    exit 0  # couldn't parse payload
fi

IFS=$'\x1f' read -r PROMPT CWD SID <<< "$parsed"
PROMPT="$(printf '%s' "$PROMPT" | head -c 1000)"

# Is this the session's first message? The marker file says a lookup was
# already tried, so on every later message this costs one file test and starts
# no process. The session id is read by position, as the last field: the split
# above stops at the prompt's first newline and so loses it on a multi-line
# message (#41), and most first messages have several lines. Without a usable
# id nothing tells one message from the next, so no message is the first.
FM_SID="${parsed##*$'\x1f'}"
FM_MARKER=""
case "$FM_SID" in
    "" | *[!A-Za-z0-9._-]*) ;;
    *) [ -e "$J5_STATE_DIR/first-message-$FM_SID" ] || FM_MARKER="$J5_STATE_DIR/first-message-$FM_SID" ;;
esac
if [ -n "$FM_MARKER" ]; then
    FM_REST="${parsed%$'\x1f'*}"
    FM_CWD="${FM_REST##*$'\x1f'}"
    # A message with no words in it is not the first message; wait for one.
    case "${FM_REST%$'\x1f'*}" in
        *[![:space:]]*) ;;
        *) FM_MARKER="" ;;
    esac
fi

# Correction-signal regex. Case-insensitive. Cost balance: a false positive is
# one cheap memory_search; a false negative is the kind of "you already told me
# this" failure that costs trust and burns context. Lean inclusive.
#
# Three families of signals:
#   1. Hard corrections — explicit reversal of the model's last action
#      ("actually", "wrong", "incorrect", "you forgot", "no, that")
#   2. Soft corrections — language that implies "what you did wasn't what I
#      wanted" without naming it as an error ("does not match",
#      "i wanted/meant/needed", "should have", "supposed to",
#      "has nothing to do with", "not what i", "stop doing")
#   3. Method-questioning — implicit correction by interrogating the approach
#      ("why is(n't)", "are you using/doing/sure", "have you")
#
# All three families fire, e.g.: "this does not match the size", "i wanted this
# integrated into", "why is it not rendering", "are you using J5 at all".
if ! printf '%s' "$PROMPT" | grep -qiE '(^|[^[:alnum:]_])(actually[[:space:],]|wrong[[:space:],]|incorrect|course[- ]?correct|already[[:space:]]+(told|said|mentioned)|you[[:space:]]+forgot|that.?s[[:space:]]+not[[:space:]]+(right|true)|no,?[[:space:]]+(that|you)|does[[:space:]]?n.?t[[:space:]]+match|doesn.?t[[:space:]]+work|i[[:space:]]+(wanted|meant|need(ed)?)|why[[:space:]]+(is|isn.?t|are|aren.?t|did|did[[:space:]]?n.?t)|should[[:space:]]+(have|n.?t)|supposed[[:space:]]+to|has[[:space:]]+nothing[[:space:]]+to[[:space:]]+do|are[[:space:]]+you[[:space:]]+(using|doing|even|sure|going)|have[[:space:]]+you|stop[[:space:]]+(doing|making|asking|trying)|not[[:space:]]+what[[:space:]]+i|that.?s[[:space:]]+not[[:space:]]+what|(it.?s|is|its)[[:space:]]+not[[:space:]]+(floating|rendering|working|matching|aligned|right|correct|here|there|how|what)|(taller|shorter|bigger|smaller|wider|narrower|larger|broken)[[:space:]]+(than|now))'; then
    [ -n "$FM_MARKER" ] || exit 0  # not a correction — silent no-op
    IS_CORRECTION=0
else
    IS_CORRECTION=1
fi

# Mark this turn as having seen a correction. Pairs with
# memory-discipline-enforce.js's Stop-block: the model can't end a turn where
# the user corrected it AND no memory_search happened. Best-effort — silent on
# failure to avoid breaking the user prompt path.
if [ "$IS_CORRECTION" -eq 1 ] && [ -n "$SID" ]; then
    DISCIPLINE_DIR="$(j5_state_dir)"
    DISCIPLINE_FILE="$DISCIPLINE_DIR/memory-discipline-$SID.json"
    mkdir -p "$DISCIPLINE_DIR" 2>/dev/null
    python -I -c "
import json, sys, os
path = sys.argv[1]
try:
    state = {}
    if os.path.exists(path):
        with open(path) as f:
            state = json.load(f) or {}
    state['correction_seen'] = True
    # Reset searches counter when a NEW correction fires, so the Stop-block
    # is gated on 'searches since this correction', not lifetime.
    state['searches_at_correction'] = state.get('searches', 0)
    with open(path, 'w') as f:
        json.dump(state, f)
except Exception:
    pass
" "$DISCIPLINE_FILE" 2>/dev/null
fi

# ---------------------------------------------------------------------------
# First message of the session: look up memories with its text, once.
# ---------------------------------------------------------------------------
if [ -n "$FM_MARKER" ]; then
    # The marker is written before anything slow, and the lookup runs only if
    # it took: one attempt per session, whatever happens next. A state folder
    # that cannot be written must not turn every message into a first one.
    [ -d "$J5_STATE_DIR" ] || mkdir -p "$J5_STATE_DIR" 2>/dev/null
    : > "$FM_MARKER" 2>/dev/null
    FM_QUERY=""
    if [ -e "$FM_MARKER" ]; then
        # The query is the user's own words. A block of context the client put
        # in front of them describes the client, not the work, and can run to
        # thousands of characters, so it goes before the text is cut. Read from
        # the payload itself, so newlines in the prompt cost nothing here.
        # -I keeps the project folder off the import path: this runs inside
        # the project, where a file named like a standard module would
        # otherwise be imported in its place.
        FM_QUERY="$(printf '%s' "$J5_PAYLOAD" | python -I -c '
import json, re, sys

try:
    prompt = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace")).get("prompt") or ""
    if not isinstance(prompt, str):
        prompt = ""
    text = re.sub(r"<system-reminder>.*?(?:</system-reminder>|\Z)", " ", prompt, flags=re.S)
    # A scheduled task carries the same standing prompt on every run, so it
    # is not a first message: the lookup would return the same rows each time.
    if re.match(r"\s*<scheduled-task\b", text):
        text = ""
    # Other wrapper tags go; the words inside them stay.
    text = re.sub(r"</?[A-Za-z][\w-]*(?:\s[^<>]*)?>", " ", text)
    words = " ".join(text.split())
    # The opening of a message names the work; the rest dilutes the match.
    if len(words) > 300:
        words = words[:300].rsplit(" ", 1)[0]
    sys.stdout.buffer.write(words.encode("utf-8"))
except Exception:
    pass
' 2>/dev/null)"
    fi

    # An unavailable container is reported at session start; saying it again
    # here would only put a notice in front of the user's first message.
    if [ -n "$FM_QUERY" ] && j5_require_canonical_container; then
        export NB_CWD="$(j5_project_cwd "$FM_CWD")"
        export NB_QUERY="$FM_QUERY"

        output="$(docker exec -i -e NB_CWD -e NB_QUERY johnny-five python - <<'FIRSTPY' 2>/dev/null
import asyncio, json, os, sys

# Rank this one lookup by how well a row matches the message: semantic
# similarity plus keyword overlap. The engine's usual score also counts how
# recently and how often a row was read and how important it was marked. Those
# terms put the same long-standing rows first whatever the message says, which
# is the fault this lookup exists to get around (issue #65). These are the
# engine's own documented settings; set here, they apply to this process only.
os.environ.update({'MEMORY_BETA': '0', 'MEMORY_GAMMA': '0', 'MEMORY_DELTA': '0'})

# A `project` row with one of these tags is a session checkpoint. The newest
# is printed in full at session start and the others are older versions of the
# same thing. Mirrors claude_memory.db.queries.SESSION_STATE_TAGS and the
# session-start hook; spelled out because this also runs against older servers.
CHECKPOINT_TAGS = frozenset(('session-state', 'precompact', 'kind:session-state'))

ROWS_ASKED = 10
ROWS_SHOWN = 5
# Below this semantic similarity a row is only loosely related to the message.
# Showing nothing is better than showing five of those at every session start.
MIN_SIMILARITY = 0.40

def emit(context_str):
    sys.stdout.write(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": context_str,
        }
    }))
    sys.stdout.flush()

async def main():
    cwd = os.environ.get('NB_CWD', '') or ''
    query = os.environ.get('NB_QUERY', '') or ''
    if not query.strip():
        return
    # This lookup is an extra. On any failure it stays silent, so an error
    # never becomes a notice in front of the user's first message.
    try:
        from claude_memory.mcp.tools import tool_memory_search
        result = await tool_memory_search(query=query, project_dir=cwd, top_k=ROWS_ASKED)
    except Exception:
        return

    rows = []
    for r in result.get('results') or []:
        # Only a `project` row can be a checkpoint: durable lessons and
        # preferences carry the same tags and are never skipped for them.
        if r.get('type') == 'project' and CHECKPOINT_TAGS.intersection(r.get('tags') or []):
            continue
        # A server that does not report the similarity keeps its rows.
        if r.get('semantic_score', 1.0) < MIN_SIMILARITY:
            continue
        rows.append(r)
        if len(rows) == ROWS_SHOWN:
            break
    if not rows:
        return

    lines = ["# Memories matching this session's first message"]
    for r in rows:
        day = (r.get('created_at') or '')[:10]
        preview = (r.get('content') or '')[:240].replace('\n', ' ').strip()
        lines.append(f"- [{r.get('type', '?')}, {day}] {preview}")
    lines.append("")
    lines.append(
        "(Looked up once, with the opening of this session's first message. "
        "Use memory_search for anything more specific.)"
    )
    emit('\n'.join(lines))

asyncio.run(main())
FIRSTPY
)"
        if [ $? -eq 0 ] && [ -n "$output" ]; then
            printf '%s' "$output"
        fi
        # The lookup already searched with this message's text, so a first
        # message that also reads like a correction gets no second search.
        exit 0
    fi
fi

[ "$IS_CORRECTION" -eq 1 ] || exit 0

if ! j5_require_canonical_container; then
    j5_emit_context "UserPromptSubmit" "correction-signal hook: $J5_CONTAINER_DIAGNOSTIC; no automatic search was run. Restore the SSE service, then start a fresh task to reload MCP tools."
    exit 0
fi

# Resolved only now: this hook runs on every prompt, and resolving the project
# costs a git call that non-correction prompts never need.
CWD="$(j5_project_cwd "$CWD")"
export NB_CWD="$CWD"
export NB_QUERY="$(printf '%s' "$PROMPT" | head -c 300)"

# With a runtime library that predates the server path, call the tool in this
# process as before.
: "${J5_SERVER_TOOL_PY:=async def j5_tool(name, arguments, in_process): return await in_process(**arguments)}"

IFS= read -r -d '' HOOK_PY <<'PYEOF'
import asyncio, json, os, sys

def emit(context_str):
    sys.stdout.write(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": context_str,
        }
    }))
    sys.stdout.flush()

async def main():
    cwd = os.environ.get('NB_CWD', '') or ''
    query = os.environ.get('NB_QUERY', '') or ''
    try:
        from claude_memory.mcp.tools import tool_memory_search
    except Exception as e:
        emit(f"correction-signal hook: import failed ({e}); no auto-search this turn.")
        return

    try:
        result = await j5_tool(
            "memory_search",
            {"query": query, "project_dir": cwd, "top_k": 3, "token_budget": 600},
            tool_memory_search,
        )
    except Exception as e:
        emit(f"correction-signal hook: search failed ({e}).")
        return

    hits = result.get('results') or []
    if not hits:
        emit(
            f"Correction signal detected in your last message. "
            f"memory_search found no prior lessons scoped to {cwd!r}."
        )
        return

    lines = ["# Correction-signal auto-search (possibly-relevant prior lessons)"]
    for h in hits:
        preview = (h.get('content') or '')[:220].replace('\n', ' ').strip()
        score = h.get('score', 0)
        lex = h.get('lexical_score', 0)
        lines.append(f"- (score={score:.2f}, lex={lex:.2f}) {preview}")
    lines.append("")
    lines.append(
        "(Triggered because your message matched a correction pattern. "
        "Advisory only — if these aren't the lessons you meant, ignore and continue.)"
    )
    emit('\n'.join(lines))

asyncio.run(main())
PYEOF

output="$(docker exec -i -e NB_CWD -e NB_QUERY -e J5_SERVER_URL johnny-five python - <<< "$J5_SERVER_TOOL_PY
$HOOK_PY" 2>/dev/null)"

exit_code=$?

if [ $exit_code -eq 0 ] && [ -n "$output" ]; then
    printf '%s' "$output"
fi
# Any other path: silent. Do not block user prompt submission.
