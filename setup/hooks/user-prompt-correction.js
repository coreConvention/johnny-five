'use strict';

// user-prompt-correction
// UserPromptSubmit hook. If the user's message contains a correction signal
// ("actually...", "no, that's wrong", "you already told me", etc.), auto-run
// memory_search against johnny-five and inject the top matches as
// additionalContext. Operationalises the "SEARCH ON CORRECTION" rule — stops
// the "you already told me this" failure pattern without depending on the model
// remembering to search.
//
// It also looks up memories once per session, with the text of the session's
// first message (issue #65). That message is the best description of the work
// in hand any hook gets to see: the session-start hook runs before it exists.
//   - The running memory server is asked for the 10 rows it ranks highest
//     for the message. Session checkpoints and loosely related rows are left
//     out; at most 5 are shown.
//
// Design:
//   - Every prompt waits for this hook and almost none needs a search, so
//     deciding that takes this one process and nothing else (issue #42). git
//     and docker are started only for a message that is looked up.
//   - Correction lookup: top-3 results, total content capped at 600 tokens via
//     token_budget.
//   - stdout must be a single valid JSON object (or empty for no-op).
//   - Never blocks the user's message. Failures are silent.

const fs = require('fs');
const path = require('path');
const {
  STATE_DIR,
  containerProblem,
  emitContext,
  field,
  firstBytes,
  matchingLine,
  projectDir,
  readState,
  runInContainer,
  safeReadStdin,
  statePath,
  writeState,
} = require('./lib/j5-runtime');

const EVENT = 'UserPromptSubmit';

// Correction signals. Cost balance: a false positive is one cheap
// memory_search; a false negative is the kind of "you already told me this"
// failure that costs trust and burns context. Lean inclusive.
//
// Three families, which all fire, e.g.: "this does not match the size", "i
// wanted this integrated into", "why is it not rendering", "are you using J5
// at all".
const SIGNALS = [
  // 1. Hard corrections — explicit reversal of the model's last action.
  String.raw`actually[\s,]|wrong[\s,]|incorrect|course[- ]?correct`,
  String.raw`already\s+(told|said|mentioned)|you\s+forgot|that.?s\s+not\s+(right|true)|no,?\s+(that|you)`,
  // 2. Soft corrections — language that implies "what you did wasn't what I
  //    wanted" without naming it as an error.
  String.raw`does\s?n.?t\s+match|doesn.?t\s+work|i\s+(wanted|meant|need(ed)?)`,
  String.raw`should\s+(have|n.?t)|supposed\s+to|has\s+nothing\s+to\s+do|stop\s+(doing|making|asking|trying)`,
  String.raw`not\s+what\s+i|that.?s\s+not\s+what`,
  String.raw`(it.?s|is|its)\s+not\s+(floating|rendering|working|matching|aligned|right|correct|here|there|how|what)`,
  String.raw`(taller|shorter|bigger|smaller|wider|narrower|larger|broken)\s+(than|now)`,
  // 3. Method-questioning — implicit correction by interrogating the approach.
  String.raw`why\s+(is|isn.?t|are|aren.?t|did|did\s?n.?t)|are\s+you\s+(using|doing|even|sure|going)|have\s+you`,
];
const CORRECTION = new RegExp(String.raw`(^|[^\p{L}\p{N}_])(${SIGNALS.join('|')})`, 'iu');

/**
 * What the user wrote in this message.
 *
 * Blocks of context a client puts in front of it are dropped: they describe
 * the client, not the work, and can run to thousands of characters. A
 * scheduled task's prompt is nobody's message. It is the same on every run, so
 * a lookup would return the same rows each time, and it corrects nothing.
 */
function usersWords(prompt) {
  const words = prompt.replace(/<system-reminder>[\s\S]*?(?:<\/system-reminder>|$)/g, ' ');
  return /^\s*<scheduled-task\b/.test(words) ? '' : words;
}

/** The query for a session's first message: the opening of what the user wrote. */
function openingWords(said) {
  // Wrapper tags go; the words inside them stay.
  const words = said.replace(/<\/?[A-Za-z][\p{L}\p{N}_-]*(?:\s[^<>]*)?>/gu, ' ').trim().split(/\s+/).join(' ');
  // The opening of a message names the work; the rest dilutes the match.
  const characters = Array.from(words.slice(0, 602));
  if (characters.length <= 300) return words;
  return characters.slice(0, 300).join('').replace(/ [^ ]*$/, '');
}

/**
 * The marker that says this session's first message was handled, when this is
 * that message; '' otherwise. Without a usable session id nothing tells one
 * message from the next, so no message is the first. Nor is one without words.
 */
function firstMessageMarker(session, prompt) {
  if (!/^[A-Za-z0-9._-]+$/.test(session) || !/\S/.test(prompt)) return '';
  const marker = path.join(STATE_DIR, `first-message-${session}`);
  return fs.existsSync(marker) ? '' : marker;
}

/**
 * Leaves the marker. It is written before anything slow, and the lookup runs
 * only if it took: one attempt per session, whatever happens next. A state
 * folder that cannot be written must not turn every message into a first one.
 */
function leaveMarker(marker) {
  try {
    fs.mkdirSync(path.dirname(marker), { recursive: true });
    fs.writeFileSync(marker, '');
    return true;
  } catch {
    return false;
  }
}

/**
 * Marks this turn as having seen a correction. Pairs with the Stop-block in
 * memory-discipline-enforce.js: the model can't end a turn where the user
 * corrected it AND no memory_search happened. Best-effort.
 */
function recordCorrection(session) {
  try {
    const file = statePath('memory-discipline', session);
    const state = readState(file) ?? {};
    // Counted from here, so the Stop-block is gated on "searches since this
    // correction", not on the lifetime count.
    writeState(file, { ...state, correction_seen: true, searches_at_correction: state.searches ?? 0 });
  } catch {
    // Never in the way of the user's prompt.
  }
}

const FIRST_MESSAGE_PY = String.raw`
import asyncio, json, os, sys

# The rows come back in the engine's usual order, which also counts how
# recently and how often a row was read and how important it was marked. The
# lookup goes to the running server, and the server ranks every call with the
# weights it read at start: it has no way to rank one call by match alone.

# A "project" row with one of these tags is a session checkpoint. The newest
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
        result = await j5_tool(
            "memory_search",
            {"query": query, "project_dir": cwd, "top_k": ROWS_ASKED},
            tool_memory_search,
        )
    except Exception:
        return

    rows = []
    for r in result.get('results') or []:
        # Only a "project" row can be a checkpoint: durable lessons and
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
`;

const CORRECTION_PY = String.raw`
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
`;

function main() {
  const payload = safeReadStdin();
  const prompt = field(payload?.prompt);
  const session = field(payload?.session_id);

  const marker = firstMessageMarker(session, prompt);
  const said = usersWords(prompt);
  const opening = firstBytes(said, 1000).replace(/\n+$/, '');
  const isCorrection = matchingLine(CORRECTION, opening) !== null;
  if (!marker && !isCorrection) return;

  if (isCorrection && session) recordCorrection(session);
  const firstQuery = marker && leaveMarker(marker) ? openingWords(said) : '';
  if (!firstQuery && !isCorrection) return;

  const problem = containerProblem();
  if (problem) {
    // Session start reports an unavailable container already; saying it again
    // for a plain first message would only put a notice in front of it.
    if (isCorrection) {
      emitContext(
        EVENT,
        `correction-signal hook: ${problem}; no automatic search was run. ` +
          'Restore the SSE service, then start a fresh task to reload MCP tools.',
      );
    }
    return;
  }

  const project = projectDir(field(payload.cwd));
  // The first-message lookup already searches with this message's text, so a
  // first message that also reads like a correction gets no second search.
  process.stdout.write(
    firstQuery
      ? runInContainer(FIRST_MESSAGE_PY, { NB_CWD: project, NB_QUERY: firstQuery })
      : runInContainer(CORRECTION_PY, { NB_CWD: project, NB_QUERY: firstBytes(opening, 300) }),
  );
}

try {
  main();
} catch {
  // Do not block user prompt submission.
}
