#!/usr/bin/env node
// memory-discipline-enforce.js
// Stop hook. Reads per-session counters written by memory-discipline-track.js.
// Blocks Stop when the current turn had ≥3 file edits and 0 johnny-five
// memory writes (memory_store or memory_update) — forcing the assistant to
// either store or update a lesson, or explicitly justify the turn before ending.
//
// Pairs with memory-discipline-track.js (PostToolUse).
// State files live below the deployed hook directory.
//
// NOTE: this is a COMMAND-type Stop hook. It only reads a local state file and
// never calls an MCP tool, so it works even though MCP servers are shut down at
// stop time (which is why a PROMPT-type Stop hook that tries to call memory_store
// cannot work — see docs/INTEGRATION.md).
//
// Bypass / override:
//   - If state already shows stop_overrides field set to true, the hook
//     allows the Stop and resets the counters, which clears the flag
//     (one-shot bypass set by the assistant).
//   - The block can be lifted permanently for a session by writing
//     {"disabled": true} into the state file.
//
// Output protocol (Stop hook):
//   - {"decision": "block", "reason": "..."} → blocks Stop, reason injected
//   - exit 0 with no output → allows Stop
//
// Counters reset on every allowed Stop that ends a turn: the all-clear, the
// one-shot bypass, and the re-entry Stop that answers a block. Any exit that
// allows a Stop without resetting carries this turn's edits and correction into
// the next turn, which is then blocked for work it never did (issue #58).

const {
  isStopHookReentry,
  readState,
  safeReadStdin,
  statePath,
  writeState,
} = require('./lib/j5-runtime');

const HEAVY_EDIT_THRESHOLD = 3;

// Starts the next turn from zero. Drops the bypass flag and any correction
// marker with the counts; only a session-level disable outlives a turn.
function resetCounters(p, prior = {}) {
  const fresh = { edits: 0, stores: 0, searches: 0, turnStart: Date.now() };
  if (prior.disabled === true) { fresh.disabled = true; }
  writeState(p, fresh);
}

function main() {
  const payload = safeReadStdin();
  if (!payload) { process.exit(0); }

  const sessionId = payload.session_id || 'unknown';
  const sp = statePath('memory-discipline', sessionId);
  const state = readState(sp, { edits: 0, stores: 0 });

  // Only enforce on the FIRST stop attempt of a turn, not on re-entry where
  // the assistant is already responding to a block (avoids loops). The turn
  // ends here, so reset now: this also consumes a bypass flag written in answer
  // to the block, instead of leaving it for the next turn's Stop.
  if (isStopHookReentry(payload)) {
    resetCounters(sp, state);
    process.exit(0);
  }

  // Honor session-level disable
  if (state.disabled === true) { process.exit(0); }

  // Honor one-shot bypass
  if (state.stop_overrides === true) {
    resetCounters(sp, state);
    process.exit(0);
  }

  const edits = Number(state.edits || 0);
  const stores = Number(state.stores || 0);
  const searches = Number(state.searches || 0);
  const correctionSeen = state.correction_seen === true;
  const searchesAtCorrection = Number(state.searches_at_correction || 0);

  const heavyTurn = edits >= HEAVY_EDIT_THRESHOLD;
  const stored = stores >= 1;

  // Gate 1: heavy turn without store. Existing behaviour.
  if (heavyTurn && !stored) {
    const reason =
      `Memory-discipline check: this turn made ${edits} file edits but did not call ` +
      `\`mcp__johnny-five__memory_store\` or \`memory_update\` once. Before ending, decide:\n\n` +
      `  (a) Store at least one lesson/project memory now (preferred). Search first ` +
      `with \`memory_search\`; if the lesson already exists, \`memory_update\` it ` +
      `(that counts), otherwise \`memory_store\` with ` +
      `project_dir set to the repository's main checkout (from a worktree too) ` +
      `and importance ≥6 for genuine lessons. ` +
      `What to capture: user corrections, non-obvious bug root causes, silent ` +
      `typo/config-mismatch gotchas, ★ Insight architectural connections, patterns ` +
      `likely to recur. Then end the turn — the next Stop will pass.\n\n` +
      `  (b) If this turn really had nothing worth remembering (pure refactor with ` +
      `no surprises, mechanical rename, etc.), bypass the check by writing ` +
      `\`{"stop_overrides": true}\` into ` +
      `the deployed hook state file for session ${sessionId} (merge with ` +
      `existing state) before re-attempting Stop. Use sparingly — bypass means ` +
      `the lesson capture trail goes silent for this turn.`;

    process.stdout.write(JSON.stringify({ decision: 'block', reason }));
    process.exit(0);
  }

  // Gate 2: correction happened, no search since. Enforces SEARCH-FIRST
  // when the user corrects you. The user-prompt-correction.sh hook sets
  // `correction_seen` and snapshots `searches_at_correction` when it fires;
  // this gate refuses Stop until at least one new memory_search has been
  // logged AFTER the correction.
  if (correctionSeen && searches <= searchesAtCorrection) {
    const reason =
      `Memory-discipline check: a correction signal fired this turn ` +
      `(user-prompt-correction.sh detected one of "actually", "does not match", ` +
      `"i wanted", "why is", "are you using", etc.) but no \`mcp__johnny-five__memory_search\` ` +
      `call has happened since. Before ending, run a memory_search relevant to ` +
      `the user's correction (search for the topic, scoped to the project_dir ` +
      `in the Resume Context header) so ` +
      `you can check whether you already had the answer stored.\n\n` +
      `Search-first is the load-bearing rule of the self-improvement loop. ` +
      `When the user corrects you, the most common cause is that you skipped a ` +
      `lesson that was already in johnny-five — searching turns "I should have ` +
      `known" into "I'll fix this and avoid the same trap next time."\n\n` +
      `If this correction genuinely needs no memory context (e.g., a typo fix ` +
      `or a stylistic nit), bypass with \`{"stop_overrides": true}\` in ` +
      `the deployed hook state file for session ${sessionId}.`;

    process.stdout.write(JSON.stringify({ decision: 'block', reason }));
    process.exit(0);
  }

  // All gates pass — allow stop, reset counters for next turn.
  resetCounters(sp);
  process.exit(0);
}

main();
