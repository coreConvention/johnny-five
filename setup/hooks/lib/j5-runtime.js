'use strict';

const fs = require('fs');
const path = require('path');

const STATE_TTL_MS = 7 * 24 * 60 * 60 * 1000;
const HOOKS_DIR = path.resolve(__dirname, '..');
const STATE_DIR = path.join(HOOKS_DIR, 'state');

// Compose services that share the johnny-five name but are not memory servers.
// Mirrors J5_KNOWN_SIBLINGS in j5-runtime.sh; tests/test_hook_contracts.py ties
// both to the container_name values in docker-compose.yml.
const KNOWN_SIBLINGS = ['johnny-five-dashboard'];

function safeReadStdin() {
  try {
    return JSON.parse(fs.readFileSync(0, 'utf-8'));
  } catch {
    return null;
  }
}

function safeSessionId(sessionId) {
  return String(sessionId || 'unknown').replace(/[^A-Za-z0-9._-]/g, '_');
}

function stateDir() {
  fs.mkdirSync(STATE_DIR, { recursive: true });
  return STATE_DIR;
}

function statePath(prefix, sessionId) {
  return path.join(stateDir(), `${prefix}-${safeSessionId(sessionId)}.json`);
}

function cleanupOldStateFiles(prefix) {
  try {
    const dir = stateDir();
    const now = Date.now();
    for (const file of fs.readdirSync(dir)) {
      if (!file.startsWith(`${prefix}-`)) continue;
      const candidate = path.join(dir, file);
      try {
        if (now - fs.statSync(candidate).mtimeMs > STATE_TTL_MS) {
          fs.unlinkSync(candidate);
        }
      } catch {
        // Per-file cleanup is best-effort.
      }
    }
  } catch {
    // State cleanup must never block a hook.
  }
}

function readState(candidate, fallback = {}) {
  if (!fs.existsSync(candidate)) return { ...fallback };
  try {
    return JSON.parse(fs.readFileSync(candidate, 'utf-8'));
  } catch {
    return { ...fallback };
  }
}

function writeState(candidate, state) {
  try {
    fs.writeFileSync(candidate, JSON.stringify(state));
  } catch {
    // State persistence is best-effort.
  }
}

function isStopHookReentry(payload) {
  return payload?.stop_hook_active === true;
}

/** A payload field as text. A list or an object, which some clients send for a command, becomes its JSON. */
function field(value) {
  if (!value) return '';
  return typeof value === 'object' ? JSON.stringify(value) : String(value);
}

/** The start of `text`, at most `limit` bytes of UTF-8, cut between characters. */
function firstBytes(text, limit) {
  const bytes = Buffer.from(text, 'utf8');
  let end = Math.min(limit, bytes.length);
  while (end < bytes.length && (bytes[end] & 0xc0) === 0x80) end -= 1;
  return bytes.toString('utf8', 0, end);
}

/** The first match of `pattern` in any one line of `text`, or null. A match never spans two lines. */
function matchingLine(pattern, text) {
  for (const line of text.split('\n')) {
    const match = pattern.exec(line);
    if (match) return match;
  }
  return null;
}

/** Prints the JSON that puts `text` in front of the model, spaced as the container's json.dumps spaces it. */
function emitContext(event, text) {
  process.stdout.write(
    `{"hookSpecificOutput": {"hookEventName": ${JSON.stringify(event)}, "additionalContext": ${JSON.stringify(text)}}}`,
  );
}

/** Runs a program to its end. `out` is what it printed, without the closing newline. */
function run(program, args, options = {}) {
  // Loaded here: a hook with nothing to look up never needs it.
  const { spawnSync } = require('child_process');
  const result = spawnSync(program, args, {
    // Windows looks for a program in the current folder before PATH, and a hook
    // runs inside the project. Started from the hooks folder, a docker.exe or
    // git.exe lying in the project is never the one found (issue #69).
    cwd: HOOKS_DIR,
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024,
    stdio: ['pipe', 'pipe', 'ignore'],
    windowsHide: true,
    ...options,
  });
  return { ok: result.status === 0, out: (result.stdout ?? '').replace(/[\r\n]+$/, '') };
}

function isDirectory(candidate) {
  try {
    return candidate !== '' && fs.statSync(candidate).isDirectory();
  } catch {
    return false;
  }
}

/**
 * The project_dir a hook scopes Johnny-Five calls to, given the payload's cwd.
 *
 * The same answer as j5_project_cwd in j5-runtime.sh, which explains the order:
 * J5_PROJECT_DIR, else the main checkout of the git repository, else the
 * session's folder. tests/test_hook_contracts.py runs both on the same cases.
 */
function projectDir(payloadCwd) {
  if (process.env.J5_PROJECT_DIR) return process.env.J5_PROJECT_DIR;
  // A malformed or stale payload must never become a memory scope.
  const session = isDirectory(payloadCwd) ? payloadCwd : process.cwd().replaceAll(path.sep, '/');
  // An inherited GIT_DIR would make git ignore -C and answer for another repository.
  const env = { ...process.env };
  for (const name of ['GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR']) delete env[name];
  // Git before 2.31 does not know --path-format and echoes it back as an extra
  // line, which the single-line match below rejects.
  const { out } = run('git', ['-C', path.resolve(session), 'rev-parse', '--path-format=absolute', '--git-common-dir'], { env });
  const mainCheckout = /^(.+)[\\/]\.git$/.exec(out)?.[1] ?? '';
  return isDirectory(mainCheckout) ? mainCheckout : session;
}

/**
 * Why the canonical container cannot be used, or '' when it can.
 *
 * The hazard is a second memory server on the same database, such as a
 * WSL-spawned orphan beside the compose service (#35).
 */
function containerProblem() {
  const running = run('docker', ['ps', '--format', '{{.Names}}']).out.split(/\r?\n/);
  const alike = running.filter((name) => /johnny[-_]five/i.test(name) && !KNOWN_SIBLINGS.includes(name));
  if (alike.length === 0) return 'canonical johnny-five container is not running';
  if (!alike.includes('johnny-five')) {
    return `a non-canonical Johnny-Five-like container is running (${alike.join(' ')}); refusing to attach`;
  }
  return alike.length === 1
    ? ''
    : `multiple Johnny-Five-like containers are running (${alike.join(' ')}); refusing to attach`;
}

/** The Python that gives a script j5_tool(), which asks the memory server already running in the container. */
function serverTool() {
  try {
    return fs.readFileSync(path.join(__dirname, 'j5-server-tool.py'), 'utf8');
  } catch {
    // Installed without that file: call the tool in the script's own process.
    return 'async def j5_tool(name, arguments, in_process, repeatable=True): return await in_process(**arguments)\n';
  }
}

/** Runs a Python script in the container with `variables` in its environment. What it printed, or '' if it failed. */
function runInContainer(script, variables) {
  const env = { ...process.env };
  // An environment variable cannot hold a NUL, and a prompt can.
  for (const [name, value] of Object.entries(variables)) env[name] = value.replaceAll('\0', '');
  const forwarded = [...Object.keys(variables), 'J5_SERVER_URL'].flatMap((name) => ['-e', name]);
  const { ok, out } = run('docker', ['exec', '-i', ...forwarded, 'johnny-five', 'python', '-'], {
    env,
    input: `${serverTool()}\n${script}`,
  });
  return ok ? out : '';
}

module.exports = {
  STATE_DIR,
  cleanupOldStateFiles,
  containerProblem,
  emitContext,
  field,
  firstBytes,
  isStopHookReentry,
  matchingLine,
  projectDir,
  readState,
  runInContainer,
  safeReadStdin,
  stateDir,
  statePath,
  writeState,
};
