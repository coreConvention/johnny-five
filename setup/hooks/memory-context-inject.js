'use strict';

// memory-context-inject   (Tier 4 — enforced search-first, PreToolUse)
//
// Before an Edit/Write on a "risky" code path, or a curated risky Bash command,
// this hook runs `memory_search` against johnny-five and injects the top hits as
// additionalContext — so prior lessons appear BEFORE the model acts on the file
// or runs the command, instead of relying on the model to remember to search.
//
// Pairs with user-prompt-correction (the UserPromptSubmit-side search).
// Together they cover both ends: corrections trigger a search after a user
// message; this hook triggers a search before tool use.
//
// It runs before every tool call it is registered for and almost always has
// nothing to do, so deciding that takes this one process and nothing else
// (issue #42). git and docker are started only for a call that is looked up.
//
// Design:
//   - 5-minute per-key cache to avoid re-firing on consecutive edits to the
//     same file. State lives below the deployed hook directory.
//   - Top-2 results, total content capped at 400 tokens via token_budget.
//   - Score gate (>=0.55) so only meaningfully-relevant hits are injected.
//   - Never blocks. Failures are silent.

const fs = require('fs');
const path = require('path');
const {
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

const EVENT = 'PreToolUse';
// Long enough to suppress consecutive edits, short enough that a returning
// task gets fresh context.
const CACHE_TTL_SECONDS = 5 * 60;
const CACHE_KEEP_SECONDS = 7 * 24 * 60 * 60;

// Your own triggers go in this file, beside the hook. It is never shipped, so
// installing a newer hook leaves it alone. Each section it has replaces the
// shipped one below; a section it leaves out stays as shipped. The format is
// described in docs/INTEGRATION.md.
const LOCAL_TRIGGERS = 'memory-context-triggers.local.json';

// DELIBERATELY GENERIC EXAMPLES. The triggers worth having are the files where
// a forgotten convention bites and the commands that have burned you before.
// Over-broad ones add noise and a search each time.
//
// Patterns are JavaScript regular expressions. They ignore case and are matched
// against one line at a time.
const SHIPPED_TRIGGERS = {
  // Tools whose `file_path` is matched against `edit_paths`.
  edit_tools: ['Edit', 'Write'],
  edit_paths: ['/(src|lib|libs|app|apps)/.*\\.(ts|tsx|js|jsx|py|go|rs|cs|java|rb)$'],
  // Matched against the text of a Codex patch. What matches is taken as the file's path.
  patch_paths: ['(src|lib|libs|app|apps)[/\\\\]\\S+\\.(tsx?|jsx?|py|go|rs|cs|java|rb)'],
  // Shell commands. The first pattern that matches decides the search.
  commands: [
    { pattern: '(^|\\s)git\\s+worktree\\s+add\\b', query: 'git worktree naming convention setup', key: 'bash:git-worktree' },
    { pattern: '(^|\\s)npm\\s+(install|ci)\\b', query: 'npm install peer-deps lockfile gotchas', key: 'bash:npm-install' },
    { pattern: '(^|\\s)docker\\s+(compose|run|exec)\\b', query: 'docker container lifecycle volume gotchas', key: 'bash:docker' },
  ],
};

const isText = (value) => typeof value === 'string' && value !== '';

function compile(pattern) {
  // JavaScript reads grep's [[:space:]] as something else entirely, without an error.
  if (!/\[:\w+:\]/.test(pattern)) {
    try {
      return new RegExp(pattern, 'i');
    } catch {
      // Reported below.
    }
  }
  throw new Error(`not a usable pattern: ${JSON.stringify(pattern)}`);
}

/** Checks the sections of a trigger file and compiles their patterns. Throws with the reason one cannot be used. */
function parseTriggers(sections) {
  if (sections === null || typeof sections !== 'object' || Array.isArray(sections)) throw new Error('not a JSON object');
  const triggers = {};
  for (const [name, value] of Object.entries(sections)) {
    if (name === 'comment') continue;
    // A misspelled section would otherwise be ignored, and its triggers never fire.
    if (!Object.hasOwn(SHIPPED_TRIGGERS, name)) throw new Error(`unknown section "${name}"`);
    if (name === 'commands') {
      if (!Array.isArray(value) || !value.every((entry) => isText(entry?.pattern) && isText(entry.query) && isText(entry.key))) {
        throw new Error('"commands" entries need a "pattern", a "query" and a "key"');
      }
      triggers.commands = value.map(({ pattern, query, key }) => ({ pattern: compile(pattern), query, key }));
    } else {
      if (!Array.isArray(value) || !value.every(isText)) throw new Error(`"${name}" must be a list of texts`);
      triggers[name] = name === 'edit_tools' ? value : value.map(compile);
    }
  }
  return triggers;
}

/** The triggers in force, and why the local file is not among them when it should be. */
function loadTriggers() {
  const shipped = parseTriggers(SHIPPED_TRIGGERS);
  let text;
  try {
    text = fs.readFileSync(path.join(__dirname, LOCAL_TRIGGERS), 'utf8').replace(/^\uFEFF/, '');
  } catch (error) {
    return { triggers: shipped, problem: error.code === 'ENOENT' ? '' : `cannot be read (${error.code})` };
  }
  try {
    let sections;
    try {
      sections = JSON.parse(text);
    } catch {
      throw new Error('not valid JSON');
    }
    return { triggers: { ...shipped, ...parseTriggers(sections) }, problem: '' };
  } catch (error) {
    return { triggers: shipped, problem: error.message };
  }
}

/** Search on a file's name without its extension plus its folder's name: symbol and kind of component. */
function fileSearch(file) {
  const parts = file.split(/[\\/]+/);
  const name = parts.pop().replace(/\.[^.]*$/, '');
  return { query: `${name} ${parts.pop() ?? ''}`.trim(), key: `edit:${file}` };
}

/** What to search for before this tool call, or null when nothing about it is a trigger. */
function searchFor(tool, payload, triggers) {
  const command = firstBytes(field(payload.tool_input?.command), 500);
  if (tool === 'Bash') {
    return triggers.commands.find(({ pattern }) => matchingLine(pattern, command)) ?? null;
  }
  if (tool === 'apply_patch') {
    for (const pattern of triggers.patch_paths) {
      const match = matchingLine(pattern, command);
      if (match) return fileSearch(match[0]);
    }
    return null;
  }
  if (!triggers.edit_tools.includes(tool)) return null;
  const file = field(payload.tool_input?.file_path);
  return triggers.edit_paths.some((pattern) => matchingLine(pattern, file)) ? fileSearch(file) : null;
}

/** Whether this session already handled `key` within the cache time. Notes that it has now. */
function handledRecently(session, key) {
  const now = Math.floor(Date.now() / 1000);
  const file = statePath('memory-context-cache', session);
  const cache = readState(file) ?? {};
  if (now - (cache[key] ?? 0) < CACHE_TTL_SECONDS) return true;
  cache[key] = now;
  writeState(file, Object.fromEntries(Object.entries(cache).filter(([, at]) => at >= now - CACHE_KEEP_SECONDS)));
  return false;
}

const SEARCH_PY = String.raw`
import asyncio, inspect, json, os, sys

def emit(context_str):
    sys.stdout.write(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": context_str,
        }
    }))
    sys.stdout.flush()

async def main():
    cwd = os.environ.get('NB_CWD') or ''
    query = os.environ.get('NB_QUERY') or ''
    key = os.environ.get('NB_KEY') or ''
    try:
        from claude_memory.mcp.tools import tool_memory_search
    except Exception:
        return  # silent on import failure

    arguments = {"query": query, "project_dir": cwd, "top_k": 2, "token_budget": 400}
    # A trigger always asks the same question, so it finds the same rows. Counted
    # as used, they would rank higher each time a command matched (issue #61). A
    # server older than this hook does not accept the parameter.
    if 'record_access' in inspect.signature(tool_memory_search).parameters:
        arguments["record_access"] = False
    try:
        result = await j5_tool("memory_search", arguments, tool_memory_search)
    except Exception:
        return  # silent on search failure

    hits = result.get('results') or []
    # Score gate: only inject if at least one hit is meaningfully relevant.
    # Below 0.55 the hits tend to be tangential and add noise.
    relevant = [h for h in hits if h.get('score', 0) >= 0.55]
    if not relevant:
        return

    lines = [f"# memory-context-inject (key={key})"]
    lines.append(f"Searched J5 for: {query!r}")
    for h in relevant[:2]:
        preview = (h.get('content') or '')[:280].replace('\n', ' ').strip()
        score = h.get('score', 0)
        mid = h.get('id', '')
        lines.append(f"- ({mid}, score={score:.2f}) {preview}")
    lines.append("")
    lines.append(
        "(Auto-injected because the tool target matched a known-gotcha pattern. "
        "Skim before continuing — if these aren't relevant, ignore.)"
    )
    emit('\n'.join(lines))

asyncio.run(main())
`;

function main() {
  const payload = safeReadStdin();
  const tool = field(payload?.tool_name);
  if (!tool) return;
  const session = field(payload.session_id);

  const { triggers, problem: fileProblem } = loadTriggers();
  const search = searchFor(tool, payload, triggers);
  if (!search) {
    // Said on a call that is not looked up: a hook prints one thing, and the
    // shipped triggers must keep working meanwhile.
    if (fileProblem && !handledRecently(session, LOCAL_TRIGGERS)) {
      emitContext(
        EVENT,
        `memory-context-inject: ${LOCAL_TRIGGERS} is not used: ${fileProblem}. ` +
          `Until ${path.join(__dirname, LOCAL_TRIGGERS)} is fixed, only the shipped example triggers are in force. Tell the user.`,
      );
    }
    return;
  }

  const problem = containerProblem();
  if (problem) {
    emitContext(
      EVENT,
      `memory-context-inject: ${problem}; no automatic search was run. Restore SSE and start a fresh task to reload MCP tools.`,
    );
    return;
  }
  if (handledRecently(session, search.key)) return;

  process.stdout.write(
    runInContainer(SEARCH_PY, { NB_CWD: projectDir(field(payload.cwd)), NB_QUERY: search.query, NB_KEY: search.key }),
  );
}

try {
  main();
} catch {
  // A hook that fails must never get in the way of the tool call.
}
