# Johnny-Five Integration Guide

A deeper walkthrough than the README's Quick Start. Covers how to adopt johnny-five progressively — from "works when the model remembers" to "enforced by hooks so it can't forget" — plus tuning, daily operation, and migration.

Audience: engineers running Claude Code or Codex locally who want project-scoped memory across tasks and sessions.

---

## Table of contents

- [The tiers of integration](#the-tiers-of-integration)
- [Prerequisites](#prerequisites)
- [Tier 1 — minimal (prompt-based, advisory)](#tier-1--minimal-prompt-based-advisory)
- [Tier 2 — enforced compaction survival](#tier-2--enforced-compaction-survival)
- [Tier 3 — self-improvement loop](#tier-3--self-improvement-loop)
- [Tier 4 — enforced search-first discipline](#tier-4--enforced-search-first-discipline)
- [Configuration tuning](#configuration-tuning)
- [Typical adoption timeline](#typical-adoption-timeline)
- [Daily operation](#daily-operation)
- [Upgrade and migration](#upgrade-and-migration)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)

---

## The tiers of integration

Johnny-five can be bolted on in stages. Each tier is a strict superset of the one before, so you can start small and level up as you see value.

| Tier | What it gives you | How | Failure mode when the model forgets |
|------|-------------------|-----|--------------------------------------|
| **1. Minimal** | Claude knows the memory tools exist and is *nudged* to use them. | Prompt-type `SessionStart` + `Stop` hooks. CLAUDE.md snippet. | The model skips `memory_recall` because it's distracted; skips `memory_store` because it's about to end turn. Memory still works, just underused. |
| **2. Enforced compaction survival** | Session state *is* saved before compaction and *is* recalled after, whether the model complies or not. | Command-type `PreCompact` + `SessionStart` hooks that reach into johnny-five via `docker exec`. Mechanical-floor fallback. | Never loses more than mechanical context (branch, cwd, recent files). Model-authored is preferred but not required. |
| **3. Self-improvement loop** | Correction signals and repeat tool failures trigger automatic `memory_search` so Claude doesn't rediscover what it already learned. | Command-type `UserPromptSubmit` regex-detector + `PostToolUse` failure-pattern tracker. | Stops the "you already told me this" pattern and the "retry the same broken command three times" pattern. |
| **4. Enforced search-first** | Search-first is *mandatory*, not advisory: relevant lessons are injected before risky tool use, and the turn can't end on a heavy edit without a store or on a correction without a search. | `PreToolUse` pre-search (`memory-context-inject.sh`) + `PostToolUse` counter (`memory-discipline-track.js`) + a **command-type `Stop` enforcer** (`memory-discipline-enforce.js`) that blocks Stop. | The discipline can no longer be skipped silently — the model is forced to store the lesson or explicitly bypass. |

You do **not** need to do all four at once. Tier 1 is enough to start seeing value. Tier 2 is recommended once you've hit one painful compaction. Tier 3 once you've hit "you already told me this" twice. Tier 4 when you want the search-first loop enforced rather than trusted.

---

## Prerequisites

- Docker (any recent version; Docker Desktop or native).
- Claude Code or Codex installed.
- Python ≥ 3.8 on PATH (used by the Tier 2 hook scripts for JSON parsing; if you're on a dev machine it's almost certainly there).
- Node ≥ 18 on PATH *if* you enable Tier 3 or 4. All of their hooks run on it.
- Git Bash on Windows (MSYS/MinGW). PowerShell alone won't run the `.sh` hook scripts.

---

## Client integration matrix

| Surface | Claude Code | Codex |
|---|---|---|
| Project MCP | `.mcp.json` | `.codex/config.toml` |
| Global instructions | `~/.claude/CLAUDE.md` | `~/.codex/AGENTS.md` |
| Project instructions | `CLAUDE.md` | `AGENTS.md` |
| Global hooks | `~/.claude/settings.json` | `~/.codex/hooks.json` |
| Hook scripts | `~/.claude/hooks/` | `~/.codex/hooks/` |
| Trust review | Claude settings flow | Codex `/hooks` |

Codex runs matching hooks from every active layer concurrently. Install Johnny-Five globally once; do not duplicate its handlers in a project manifest. Codex currently executes command handlers; prompt and agent handlers are parsed but skipped.

---

## Keeping installed hooks current

Hooks run from copies in `~/.claude/hooks/` and `~/.codex/hooks/`. Merging a change to `setup/hooks/` updates neither copy. One script installs, checks and updates them for both clients:

```bash
python setup/scripts/deploy_hooks.py             # say what is behind, change nothing
python setup/scripts/deploy_hooks.py --deploy    # update what is behind
```

For each file it says one of these:

| The report says | What it means | What `--deploy` does |
|---|---|---|
| `current` | The same bytes as the commit you have checked out | nothing |
| `2 versions behind` | The same bytes as an older version in this repository's history | replaces it |
| `missing` | A hook you have installed loads this file, and it is not there | installs it |
| `locally modified, 4 lines differ` | No version in this repository's history has these bytes, so somebody edited it. A version that only another branch has counts too, and the report names its commit. So does a file reached through a link, unless it is current. A link to a file that is not there counts as missing too | leaves it alone |
| `not installed` | A hook this profile does not have | leaves it out |

The exit code is 1 when a file is behind or missing, and still is after `--deploy`. It is 0 otherwise, also when files are locally modified, and 2 when the script could not do its work.

- **To replace a locally modified file**, look at the difference, then name the file: `--deploy --profile claude --overwrite memory-context-inject.sh`. If the edit is trigger patterns, move them to [your own trigger file](#your-own-triggers) first.
- **To install a hook you do not have**, name it: `--deploy --profile claude --add tool-failure-tracker.js`, or `--add all`. The files it loads come with it. A hook runs only when your settings name it, and the script never edits settings.
- **When a file a hook loads is locally modified**, the hook keeps its old version and the report says what it waits for. The new version might need something the modified file does not have.
- **You can run it while sessions are open.** Each file is replaced in one step, and the files a hook loads arrive before the hook. What was replaced is kept in `backup-<date and time>` in the hooks folder. Windows does not let a script be replaced while it runs, so the deploy waits up to 15 seconds, then says which file it could not replace. Run it again.
- **It deploys merged work only.** Every open session runs the installed hooks, so the commit you have checked out must be on `origin/main`. The report works on any commit. Files are installed as they are committed, whatever `core.autocrlf` did to the working copies.
- It only ever writes the files this repository ships. Your settings, `*.local.json` files and other people's hooks in the same folder stay as they are.
- **Links**: `--overwrite` puts the file in place of a link to it. When `lib` is itself a link, `--overwrite lib/<file>` writes the file in the folder the link leads to. When the whole hooks folder is a link, the script works in the folder it leads to.

### After every pull

To have this done by itself, run this once in the main checkout, in a POSIX shell or in PowerShell:

```bash
git config core.hooksPath "$(git rev-parse --show-toplevel)/.githooks"
```

From then on, a pull or merge on the default branch that changes `setup/hooks/` runs `--deploy` and prints one line, for example `johnny-five hooks: claude 3 updated, 1 locally modified; codex 3 updated`. It cannot fail the pull. On other branches and in other worktrees it does nothing. A pull that rebases your own commits does not start it; run `--deploy` yourself then.

Git uses that folder in place of `.git/hooks`, for this clone only, and runs whatever hooks are in it. So do not check out or merge a branch you do not trust in the main checkout. If you have hooks of your own there, copy `.githooks/post-merge` beside them instead. To switch it off: `git config --unset core.hooksPath`.

---

## Tier 1 — minimal (prompt-based, advisory)

This is the path the main [README](../README.md) walks through. The short version:

1. **Start the canonical SSE service**:
   ```bash
   docker build -t johnny-five:latest .
   docker volume create johnny-five-data
   docker compose up -d
   ```
2. **Add client-specific MCP config** using the matrix above. Codex uses the pinned [`../setup/codex/config.toml.snippet`](../setup/codex/config.toml.snippet).
3. **Copy CLAUDE.md rules**:
   ```bash
   cat setup/CLAUDE.md.snippet >> ~/.claude/CLAUDE.md
   ```
4. **Copy the basic hook config**:
   ```bash
   # if ~/.claude/settings.json doesn't exist
   cp setup/hooks.json.snippet ~/.claude/settings.json

   # if it exists, merge the `hooks` key manually with jq or a text editor
   ```
5. **Verify**: `docker ps --filter name=johnny-five` must show the one canonical container. Start a fresh client task/session and run `memory_stats`.

That's it. Memory works. Claude is *told* about it. It'll use memory most of the time and miss sometimes.

**When Tier 1 is enough:** you want to try johnny-five out, have casual Claude Code usage, or your sessions rarely approach the compaction limit.

---

## Tier 2 — enforced compaction survival

### The problem Tier 1 doesn't solve

Claude Code compacts context when it fills up. Compaction strips prompt-specific instructions and collapses earlier turns into a summary. If you were three steps into an orchestrator prompt, post-compaction you have a summary that omits the prompt's labels, gates, and conventions. The prompt-type `PreCompact` hook in Tier 1 *asks* Claude to save state — but if the model is mid-task or misreads the hook, the save doesn't happen and the next session has nothing to resume from.

### The Tier 2 fix

Two command-type hooks bridge into johnny-five via `docker exec` (no new transport required):

- `precompact-enforce.sh` runs on `PreCompact` after the prompt-type hook. It queries johnny-five for a recent `session-state` memory scoped to the current project. If found (model complied), it emits `{"continue": true}`. If not, it *writes a mechanical floor* itself — branch name, cwd, `git status --porcelain`, session id — with tags `[session-state, precompact, mechanical-floor]`, importance 7. The branch, cwd and status come from the session's own checkout, so a floor written in a git worktree names that worktree. Compaction always proceeds; there is always something to resume from.
- `session-start-recall.sh` runs on `SessionStart`. It calls `memory_recall` scoped to the project directory (see [How hooks choose `project_dir`](#how-hooks-choose-project_dir)), formats the top results as a Markdown `# Resume Context` block, and emits `hookSpecificOutput.additionalContext`. The recall is ranked against the work in hand, taken from the first of these that exists: the opening of the project's newest session-state; on a topic branch, the branch name and the subjects of its last three non-merge commits; otherwise no query text, which loads the always-load memories only. Older session checkpoints (`project` memories tagged `session-state`, `kind:session-state` or `precompact`) are left out of the three sections, because the newest one is already printed in full; the hook asks recall for 160 rows so the sections still fill.

### How a hook lookup reaches the server

A hook pipes a short Python script into the canonical container with `docker exec`. That script asks the memory server already running there, over its Streamable HTTP endpoint on the container's own loopback address (`http://127.0.0.1:8787/mcp`). The server has the embedding model loaded, so a lookup takes about a second.

If the server cannot be asked, for any reason, the script calls the same tool in its own process instead. That is what every lookup did before: it loads the model first, which takes 6 to 7 seconds, and then prints the same result. A hook never goes silent because the server call failed.

The server gets 5 seconds for the whole exchange, from connecting to the last byte of its answer. Past that the script stops waiting and falls back. `J5_SERVER_TIMEOUT`, set in the container's environment, changes the limit (0.1 to 60 seconds).

The pre-compaction floor is the one write a hook makes, and a write cannot simply be made again. If the server was sent the floor and did not confirm it, the script first reads the database to see whether the floor this run made is in it, matched on the timestamp the run put in the floor. It writes the floor itself only when it is not there. A session therefore always has a floor. Two cases can end with two floors, because the script cannot know better: the server's write lands after that read, or the read cannot be made because the database cannot be read. The engine then keeps the newer floor and archives the other, as it does for every repeated snapshot.

Set `J5_SERVER_URL` if the server inside the container listens on another port. Only a loopback address is ever used; anything else is ignored and the script falls back.

### How hooks choose `project_dir`

Johnny-Five keeps a project memory only for requests with the same `project_dir`, compared as a path (case and slash style fold on Windows). Every checkout of a repository must therefore send the same directory. All hooks resolve it the same way, through `j5_project_cwd` in [`setup/hooks/lib/j5-runtime.sh`](../setup/hooks/lib/j5-runtime.sh) or `projectDir` in [`setup/hooks/lib/j5-runtime.js`](../setup/hooks/lib/j5-runtime.js), in this order:

1. **`J5_PROJECT_DIR`**, when set, is used as-is. Set it for a separate clone, which git cannot link to the main checkout.
2. **Inside a git repository, the main checkout**: the parent of `git rev-parse --path-format=absolute --git-common-dir`. A linked worktree, the main checkout and any subdirectory of either all give the same answer.
3. **Otherwise the session directory**: the hook payload's `cwd`, or the hook's working directory when the payload has none or names a directory that no longer exists.

Manual `memory_*` calls must pass the same value, or they read and write a different scope from the hooks. Inside a git repository:

```bash
dirname "$(git rev-parse --path-format=absolute --git-common-dir)"
```

Repositories whose git directory is not a `.git` folder in the main checkout (bare repositories, submodules, `git clone --separate-git-dir`) fall through to step 3, as does git older than 2.31. Set `J5_PROJECT_DIR` for those. Also set it on Windows when a repository is reached through a junction, a `subst` drive or a mapped network drive: git resolves those in a worktree but not in the main checkout, so the two would report different paths.

### Installation

1. **Install the scripts** in your global hooks directory. The runtime library they load comes with them:
   ```bash
   python setup/scripts/deploy_hooks.py --deploy --profile claude --add session-start-recall.sh precompact-enforce.sh
   ```
   Every hook loads `lib/j5-runtime.sh` or `lib/j5-runtime.js` from the folder it is installed in. Without its library a hook adds nothing to the session. `lib/j5-server-tool.py` is what the hooks send to the container to ask the running server; without it every lookup loads the model again, which takes 6 to 7 seconds.
2. **Replace (or merge)** your `~/.claude/settings.json` hooks with [`setup/hooks.json.enforced.snippet`](../setup/hooks.json.enforced.snippet). The key additions:
   - `SessionStart` command hook points to `session-start-recall.sh`.
   - `PreCompact` is a two-hook chain: existing prompt + new command.
3. **Verify** by manually firing each hook:
   ```bash
   printf '{"session_id":"verify","cwd":"%s","hook_event_name":"SessionStart","source":"startup"}' "$(pwd)" | bash ~/.claude/hooks/session-start-recall.sh | head -c 500
   # Expect: JSON with hookSpecificOutput.additionalContext

   printf '{"session_id":"verify","cwd":"%s","hook_event_name":"PreCompact","trigger":"manual"}' "$(pwd)" | bash ~/.claude/hooks/precompact-enforce.sh
   # Expect: JSON with "continue": true
   ```

### What you get

- No more "the previous session compacted and I lost my context" — the resume block is always injected.
- No more wondering if the model remembered to save — the mechanical floor is a safety net.
- Zero new johnny-five server dependencies. `docker exec` reaches into the running container and asks the server there, or calls the MCP tool functions directly if it cannot.

### Container naming

The scripts require exactly one running container named `johnny-five`. If another Johnny-Five-like container exists, they refuse to attach and never start anything. Restore only the canonical Compose service; after MCP restoration, start a fresh client task/session.

---

## Tier 3 — self-improvement loop

### The problems Tier 3 solves

- **"I already told you this."** You correct Claude. It apologises. Same mistake next session. Root cause: the correction wasn't stored, OR was stored but never surfaced when relevant.
- **"Why did you run that failing command three times?"** A tool fails with the same error twice. Claude retries a third time with minor variations. Time wasted on exhausted approaches rather than root-cause diagnosis.

### The Tier 3 fix

Two more command-type hooks:

- `user-prompt-correction.sh` (UserPromptSubmit) regex-matches the user's message for correction signals (`actually`, `wrong`, `incorrect`, `already told`, `you forgot`, `that's not right`, `course-correct`, `no, that/you`). On a match, it runs `memory_search` with the message as query, `token_budget=600`, top-3, and injects the results as `additionalContext`. Claude sees "possibly-relevant prior lessons" before responding to the correction.
- The same hook also looks up memories **once per session, with the text of the session's first message**. That message is the best description of the work in hand any hook sees: the session-start hook runs before it exists, and can only go by the last session-state or the branch. The hook takes the user's own words (a block of context the client puts in front of them is dropped, and so is a scheduled task's standing prompt), asks the engine for the 10 rows that best match them, and prints up to 5 under `# Memories matching this session's first message`. Older session checkpoints and rows that are only loosely related are left out, so it can print nothing. The rows come back in the server's usual ranking, which also counts how recently and how often a row was read and how important it was marked. The lookup goes to the running server, and the server cannot rank one call by match alone (#74). A marker file, `~/.claude/hooks/state/first-message-<session>`, records that the lookup was tried, so every later message costs one file test and no call into the container. The first message itself waits for one container call.
- `tool-failure-tracker.js` (PostToolUse) hashes `(tool_name, tool_input)` per call. After the third failure of the same signature in a session, injects an advisory: "before retrying, consider `memory_search` for prior workarounds." Session state persists to `~/.claude/hooks/state/tool-failures-<session>.json`; files older than 7 days are cleaned up automatically.

### Installation

1. **Install the scripts**:
   ```bash
   python setup/scripts/deploy_hooks.py --deploy --profile claude --add user-prompt-correction.sh tool-failure-tracker.js
   ```
   The settings name the `.sh` file. It only starts Node on the `.js` file beside it, so the two are installed together.
2. **Extend** `~/.claude/settings.json` with the `UserPromptSubmit` and `PostToolUse` entries from [`setup/hooks.json.enforced.snippet`](../setup/hooks.json.enforced.snippet). If you already have other `PostToolUse` hooks (e.g. a context-monitor), **add** the tool-failure-tracker to the array rather than replacing.
3. **Verify** with synthetic payloads:
   ```bash
   # first message of a session: one lookup with the message's own text
   echo '{"session_id":"verify-1","cwd":"'"$(pwd)"'","prompt":"a sentence about work you have stored memories for"}' \
     | bash ~/.claude/hooks/user-prompt-correction.sh
   # expect: JSON with additionalContext, or empty output when nothing matches well.
   # Use a new session_id to repeat this step: the lookup runs once per session.

   # a later message with a correction signal
   echo '{"session_id":"verify-1","cwd":"'"$(pwd)"'","prompt":"actually you already told me about X"}' \
     | bash ~/.claude/hooks/user-prompt-correction.sh
   # expect: JSON with additionalContext

   # a later message without one
   echo '{"session_id":"verify-1","cwd":"'"$(pwd)"'","prompt":"hello"}' \
     | bash ~/.claude/hooks/user-prompt-correction.sh
   # expect: empty output

   # failure-tracker: run three times with the same tool_input
   for i in 1 2 3; do
     echo '{"session_id":"t","tool_name":"Bash","tool_input":{"command":"ls /nope"},"tool_response":{"error":"nope"}}' \
       | node ~/.claude/hooks/tool-failure-tracker.js
     echo ""
   done
   # expect: silent, silent, JSON advisory on the third
   ```

### A note on prompt-type vs command-type Stop hooks

The `setup/hooks.json.snippet` (Tier 1) ships a **prompt-type** `Stop` hook that asks Claude to reflect before ending. A prompt-type Stop hook **cannot reach MCP tools** — MCP servers are shut down at Stop time — so a prompt like "now call `memory_store`" would fail. That's why the enforced snippet omits the *prompt-type* Stop hook.

It does, however, ship a **command-type** Stop hook ([Tier 4](#tier-4--enforced-search-first-discipline) below). A command-type Stop hook is just a process that reads a local state file and returns a decision — it never calls MCP, so the shutdown-at-Stop limitation doesn't apply. That's the supported way to enforce discipline at Stop.

---

## Tier 4 — enforced search-first discipline

### The problem Tier 3 doesn't solve

Tier 3 *searches* on a correction and *advises* after repeat failures, but nothing stops the model from skipping a search before a risky edit, or ending a turn where it made a dozen edits and stored nothing, or ending right after a correction without ever checking whether the answer was already in johnny-five. The discipline is still trusted, not enforced.

### The Tier 4 fix

Three hooks turn the search-first rule from advisory into mandatory:

- `memory-context-inject.sh` (**PreToolUse**) — before an `Edit`/`Write` on a risky code path, or a curated risky `Bash` command, it runs `memory_search` (top-2, `token_budget=400`, score ≥ 0.55 gate) and injects the hits as `additionalContext`, so prior lessons appear *before* the model acts. A 5-minute per-key cache prevents re-firing on consecutive edits. **The shipped path and command patterns are generic examples — put the ones for your codebase's footguns in a [local trigger file](#your-own-triggers).**
- `memory-discipline-track.js` (**PostToolUse**) — counts edits / memory writes (stores and updates) / searches for the turn into `~/.claude/hooks/state/memory-discipline-<session>.json`. Never blocks; it only feeds the enforcer.
- `memory-discipline-enforce.js` (**command-type Stop**) — reads that state file and **blocks Stop** when either: (Gate 1) the turn had ≥ 3 edits and 0 memory writes (`memory_store` or `memory_update`; updating an existing lesson counts), or (Gate 2) a correction fired this turn (`user-prompt-correction.sh` set `correction_seen`) and no `memory_search` has happened since. The block message tells the model exactly what to do.

### Installation

1. **Install the scripts**:
   ```bash
   python setup/scripts/deploy_hooks.py --deploy --profile claude --add memory-context-inject.sh memory-discipline-track.js memory-discipline-enforce.js
   ```
2. **Extend** `~/.claude/settings.json` with the `PreToolUse` and `Stop` entries and the **added** `PostToolUse` `memory-discipline-track.js` from [`setup/hooks.json.enforced.snippet`](../setup/hooks.json.enforced.snippet). If you already have `PostToolUse` hooks, **add** the tracker to the array rather than replacing it.
3. **Write [your own triggers](#your-own-triggers)**. The shipped ones are placeholders. Point yours at the files and commands in *your* repo where a forgotten convention actually bites.
4. **Verify** the Stop enforcer with a synthetic state file:
   ```bash
   # simulate a heavy turn with no store, then attempt Stop
   mkdir -p ~/.claude/hooks/state
   echo '{"edits":5,"stores":0,"searches":0}' > ~/.claude/hooks/state/memory-discipline-test.json
   echo '{"session_id":"test"}' | node ~/.claude/hooks/memory-discipline-enforce.js
   # expect: {"decision":"block","reason":"Memory-discipline check: this turn made 5 file edits ..."}
   ```

### Your own triggers

`memory-context-inject` reads them from `memory-context-triggers.local.json` in the folder it is installed in: `~/.claude/hooks/` for Claude Code, `~/.codex/hooks/` for Codex. Nothing in this repository has that name, so installing newer hooks never touches it. Do not edit the hook itself: an edited hook no longer gets updates.

```json
{
  "edit_tools": ["Edit", "Write"],
  "edit_paths": ["[\\\\/]migrations[\\\\/].*\\.sql$", "[\\\\/]api[\\\\/].*\\.(ts|py)$"],
  "patch_paths": ["migrations[\\\\/]\\S+\\.sql"],
  "commands": [
    { "pattern": "\\bmake\\s+deploy\\b", "query": "deploy checklist rollback", "key": "bash:deploy" },
    { "pattern": "\\bterraform\\s+(apply|destroy)\\b", "query": "terraform state lock gotchas", "key": "bash:terraform" }
  ]
}
```

| Section | What it holds |
|---|---|
| `edit_tools` | The tools whose target file is checked. The tool must also be in the `matcher` of your settings. |
| `edit_paths` | Patterns for the file's full path. The search uses the file's name and its folder's name. |
| `patch_paths` | Patterns for the text of a Codex patch. The part that matches is taken as the file's path. |
| `commands` | Shell commands. The first pattern that matches decides: `query` is what is searched for, and `key` names the trigger in the output and in the 5-minute cache. |

- A section you write **replaces** the shipped one. A section you leave out keeps the shipped patterns, which are at the top of [`memory-context-inject.js`](../setup/hooks/memory-context-inject.js). An empty list turns a section off.
- Patterns are JavaScript regular expressions. They ignore case and are matched against one line at a time. Write `\s` for a space, not grep's `[[:space:]]`. In JSON every backslash is doubled.
- On Windows the client sends paths with backslashes, so write `[\\/]` (in JSON `[\\\\/]`) where a path separator goes. The shipped `edit_paths` pattern only has `/`.
- Only the first 500 bytes of a command or patch are checked.
- A `"comment"` is allowed at the top level and in a `commands` entry.
- If the file cannot be used, the hook uses the shipped patterns until it is fixed. It says so, with the reason, on a call it does not look up, at most once every 5 minutes in a session.

### Bypassing the Stop block

The enforcer is meant to be overridable so it never traps you:

- **One-shot bypass** (this turn only): write `{"stop_overrides": true}` (merge with existing state) into `~/.claude/hooks/state/memory-discipline-<session>.json`, then re-attempt Stop. The block message tells the model how.
- **Disable for the whole session**: write `{"disabled": true}` into the same file.

Use bypass sparingly — every bypass is a turn where the lesson-capture trail goes silent.

### Requirements

Node ≥ 18 for the `.js` hooks. The PreToolUse script requires the same exact canonical-container identity as `session-start-recall.sh`.

---

## Configuration tuning

All scoring weights are `MEMORY_*` env vars. The defaults below are sensible for ~100–1000 memories in a multi-project developer workflow.

| Variable | Default | What it controls | When to tune |
|---|---|---|---|
| `MEMORY_ALPHA` | `0.45` | Semantic similarity weight | Rarely. This is the primary signal. |
| `MEMORY_BETA` | `0.20` | Recency | Lower (0.10) if you want older stable knowledge to rank with newer corrections. |
| `MEMORY_GAMMA` | `0.10` | Frequency (access count) | Rarely. |
| `MEMORY_DELTA` | `0.25` | Importance | Higher (0.35) if you're diligent about setting importance correctly. |
| `MEMORY_KAPPA` | `0.30` | Lexical overlap (keyword boost) | Higher (0.40–0.50) for entity-heavy queries ("what's the name of that service?"). Lower (0.15) if you see too many false-keyword-match surface. Set to 0 to disable. |
| `MEMORY_SEARCH_PRIOR_SCALE` | `0.2` | `memory_search` only: the share of beta, gamma and delta to keep; the rest goes to alpha and kappa | Higher if searches should favour recent or important memories over closer matches. `1` ranks a search with the weights above. |
| `MEMORY_RECENCY_DECAY` | `0.01` | Retrieval-time recency half-life. Default `0.01` ≈ 69-day half-life. | `0.002` (~1-year half-life) for long retention. `0.0` disables recency decay entirely. |
| `MEMORY_DECAY_RATE` | `0.995` | Daily importance-decay multiplier (aging cycle, not retrieval) | `0.9995` for slow years-scale decay. `1.0` disables. |
| `MEMORY_DEDUP_THRESHOLD` | `0.15` | Cosine distance under which a new memory merges into a duplicate | Lower (0.08) for aggressive dedup; higher (0.25) to keep near-duplicates separate. |
| `MEMORY_MERGE_MAX_CHARS` | `4000` | Size limit for a memory that near-duplicate stores merge into. Past it the oldest merged additions are dropped; the first version and the newest addition are always kept. | Higher if merged memories lose detail you want; lower to keep recurring writers' memories short. |
| `MEMORY_WARM_DAYS` | `30` | Days of inactivity before a memory demotes to warm | Shorter (14) if your DB grows fast. `180` for multi-month active window. |
| `MEMORY_COLD_DAYS` | `180` | Warm → cold | Shorter (90) for aggressive consolidation. `730` for multi-year retention. |
| `MEMORY_COLD_IMPORTANCE_THRESHOLD` | `3.0` | Max importance for cold demotion | Lower (`1.0`) to protect more memories from cold. |
| `MEMORY_AUTO_CONSOLIDATE_ENABLED` | `false` | When true, server runs aging + consolidation automatically on an interval | `true` to remove the manual cron. |
| `MEMORY_AUTO_CONSOLIDATE_INTERVAL_HOURS` | `168` | Hours between auto-consolidation cycles | `168` = weekly (recommended). Floor enforced at 60 s. |

Override them in the canonical Compose service's `environment` block, then apply the change with `docker compose up -d`. Never create a parallel container against `johnny-five-data`.

### `token_budget` on recall/search

Added in the hybrid-retrieval release. Use it any time you're injecting results into hook context — keeps the hook output from ballooning:
```python
await tool_memory_recall(
    project_dir=cwd,
    initial_context="session start",
    top_k=15,
    token_budget=1500,  # cumulative cap on returned content
)
```
Top-1 is always included even if it alone exceeds the budget (otherwise "did any memory match?" becomes ambiguous). Truncation happens at the first result that would exceed. Tiktoken-based estimation with a `len/4` fallback when tiktoken isn't installed.

### Long retention (years-scale)

Johnny-five's defaults are tuned for months-scale active memory. For multi-year retention, combine four knobs and enable auto-consolidation:

Set the years-scale values in the canonical Compose service's `environment` block and recreate that service in place with `docker compose up -d`.

Why each knob matters for long retention:

- **`MEMORY_RECENCY_DECAY=0.002`** stretches the retrieval-layer recency half-life from ~69 days to ~347 days. Year-old memories compete fairly with fresh ones in search results.
- **`MEMORY_DECAY_RATE=0.9995`** slows per-day importance decay from ~0.5% to ~0.05%. A memory stored at importance 8 takes ~4 years to decay below 3.0 rather than ~4 months.
- **`MEMORY_WARM_DAYS=180` + `MEMORY_COLD_DAYS=730`** extends the active-memory window to 6 months and cold demotion to 2 years.
- **`MEMORY_COLD_IMPORTANCE_THRESHOLD=1.0`** protects everything above very-low importance from cold demotion.
- **`MEMORY_BETA=0.10`** (from 0.20) lowers the retrieval weight on recency so older stable knowledge ranks alongside new corrections instead of always behind.
- **`MEMORY_KAPPA=0.40`** (from 0.30) bumps keyword-overlap weight — with more memories in the pool, literal keyword match becomes a more valuable rescue signal against semantic-neighbour noise.
- **Auto-consolidation weekly** keeps the cold-tier cluster count manageable without requiring an external cron.

### The `forever-keep` tag (pinning)

Add `forever-keep` to a memory's `tags` list and it becomes immortal:

- **Importance decay skips it** — importance is preserved across every aging cycle, no matter how many days without access.
- **Tier transitions skip it** — a pinned memory never demotes to warm/cold/archived and is never auto-promoted to hot either. It stays in whatever tier you put it in (usually `hot`).
- **Consolidation skips it** — never merged into a summary, never archived as an "isolated low-value" memory.

Store example:

```json
{
  "content": "User prefers Postgres over Mongo. Rationale: we lost six weeks to Mongo's lack of transactions on the old payments service. Never again.",
  "type": "user",
  "tags": ["forever-keep", "preferences", "database", "postmortem"],
  "importance": 9
}
```

`forever-keep` is a regular string tag — no schema changes, no reserved enum, no special tool. Add or remove it at any time via `memory_update`; the change takes effect on the next aging cycle. Use it sparingly for:

- Core user preferences that define how the assistant should behave
- Critical workflow rules or invariants (security rules, architectural constraints)
- Expensive-to-rediscover gotchas (postmortems, subtle bugs)
- Reference pointers the system must never forget (production URLs, ticket systems, dashboards)

Don't use it as a substitute for high importance on every memory — that would defeat the whole aging system. Treat it as the "break glass" tag for the tiny fraction of memories that are load-bearing for correct behaviour.

### Auto-consolidation scheduler

With `MEMORY_AUTO_CONSOLIDATE_ENABLED=true` the MCP server spawns a background asyncio task on startup that runs:

```
while alive:
    sleep(interval_hours * 3600)
    tool_memory_aging()       # decay + tier transitions
    tool_memory_consolidate() # cluster cold, summarise, archive originals
```

Logs to **stderr** (not stdout — stdout is the MCP protocol channel on stdio transport). Errors are caught and reported; the loop keeps running. Cancellation during shutdown is handled cleanly via asyncio's `CancelledError` protocol.

The task uses its own per-iteration DB connection via the existing `tool_memory_aging` / `tool_memory_consolidate` handlers; SQLite WAL mode handles the occasional concurrent-writer case gracefully. In practice, consolidation runs for 1–10 seconds once a week, so collision with a user memory_store call is vanishingly rare.

When to disable auto-consolidation:
- You prefer explicit, visible runs — call `memory_consolidate` manually whenever the DB gets large.
- Your deployment runs under a container orchestrator that restarts frequently enough that the background loop rarely hits its interval.
- You want predictable cost — auto-consolidation's embedding compute runs on your CPU at weekly intervals regardless of activity.

---

## Typical adoption timeline

Rough guide — adjust to taste.

- **Day 1**: Tier 1. Run the container, copy CLAUDE.md snippet, add basic hook snippet, add `.mcp.json`. Use it casually. Ask Claude to remember things as they come up.
- **Week 1**: Your memory DB has 20–50 entries. You've seen Claude recall something useful at least once. You've also seen it miss at least once. Move to Tier 2.
- **Week 2**: You've had a session compact at least once. The Tier 2 `session-start-recall.sh` hook has proven itself by surfacing a resume context from a mechanical floor. You trust it.
- **Week 3–4**: You've hit the "you already told me" frustration twice. Enable Tier 3.
- **Month 2**: You notice your DB has 300+ memories, a few hundred lessons. Run `memory_consolidate` once to cluster old cold memories. Consider tuning `MEMORY_WARM_DAYS` down.
- **Month 3+**: Maintenance. Backup periodically. Rebuild image on each johnny-five release.

---

## Daily operation

### What Claude sees at session start

With Tier 2 enabled, the first thing in Claude's context is the `# Resume Context` block from `session-start-recall.sh`. In a git worktree the header also names the session's own checkout, because every checkout of the repository shares the recalled memories, including the latest session-state. Example (abbreviated):
```markdown
# Resume Context (auto-recalled by session-start-recall hook)

Scoped to `project_dir=/projects/your-app`. 3 memories shown below, of 160 recalled.

## Last session-state (2026-04-20 23:16 UTC, importance 9.0)
```
{"prompt_file": "...", "branch": "feat/X", "current_step": "...", ...}
```

## Top lessons for this project
- Use `Pascal_Case` for database column names; we had a migration fail on this.
- The dev server needs `FOO=bar` in env; it's not in the dotenv sample.

## User preferences / feedback
- Brief output preferred; no restatement of what just happened.
```
The Last session-state section comes from a direct lookup of the project's newest session-state memory (by creation time, independent of ranking), and it prints an explicit line when none exists or when the server predates the lookup.

Claude reads this and can continue the task without asking what's going on.

### When to `memory_store` manually

Beyond what the CLAUDE.md rules say, the practical triggers are:
- You correct Claude. Claude's response should include a `memory_store` call before moving on. If it doesn't, the Tier 3 `user-prompt-correction.sh` hook will at least search for related prior lessons next time, but you've still lost the new lesson — push Claude to store it explicitly.
- You make an architectural decision ("we're going to use Postgres instead of Mongo"). One `memory_store` with `type: project`, importance 8+.
- You learn a gotcha ("the health check returns 200 even when the DB is down"). `memory_store` with `type: lesson`, importance 8+.

### Storage hygiene

Once a month, eyeball:
```bash
docker exec johnny-five python -c "
import asyncio
from claude_memory.mcp.tools import tool_memory_stats
print(asyncio.run(tool_memory_stats()))
"
```
If cold-tier count is > 30% of total, run `memory_consolidate`. If total is > 2000 and recall feels slow, consider archiving old projects' memories.

---

## Upgrade and migration

### Upgrading the image

Johnny-five is actively developed. When a new release lands:

1. **Back up the DB first** (always):
   ```bash
   mkdir -p ~/johnny-five-backups && chmod 700 ~/johnny-five-backups   # for you only
   docker exec -i johnny-five python -c "
   import sqlite3
   src = sqlite3.connect('/data/memory.db')
   dst = sqlite3.connect('/tmp/backup.db')
   src.backup(dst)
   "
   docker cp johnny-five:/tmp/backup.db ~/johnny-five-backups/memory-$(date +%Y%m%d).db
   ```
2. **Tag the current image** as a rollback target:
   ```bash
   docker tag johnny-five:latest johnny-five:prev
   ```
3. **Rebuild**:
   ```bash
   cd /path/to/johnny-five && git pull && docker build -t johnny-five:latest .
   ```
4. **Recreate the canonical Compose service in place**:
   ```bash
   docker compose up -d --force-recreate
   ```
   The external named volume `johnny-five-data` remains mounted at `/data`.
5. **Verify**: run `memory_stats` — the count should match pre-upgrade.
6. **Rollback if anything broke**: point the Compose service image at `johnny-five:prev`, then run `docker compose up -d --force-recreate`.

### Moving to a new machine

See README's "Migrate to a new machine" section. The short version: backup DB, ship backup and repo, rebuild image on target, restore backup into the new volume, then configure the client-specific MCP file and hooks.

---

## Troubleshooting

### "No memories loaded" at SessionStart

Hook output says the container is reachable but `memory_recall` returned empty for your `project_dir`. Most likely you haven't stored anything scoped to this directory yet. Check `memory_stats`; if non-zero, verify that the `project_dir` in the `# Resume Context` header matches stored `project_dir` values (see [How hooks choose `project_dir`](#how-hooks-choose-project_dir)). Hooks older than issue #38 scoped a git worktree session to the worktree's own path, so memories stored from worktrees may sit under paths no session uses any more. Move each one to its main checkout with `memory_update(memory_id=..., project_dir=...)`; the old path is kept in the memory's `metadata.previous_project_dirs`.

### `precompact-enforce.sh` always writes a mechanical floor

This means the command-type hook fires before the prompt-type hook's response is captured. That's a Claude Code event-ordering detail and out of johnny-five's control. The mechanical floor is harmless — it just means model-authored summaries are rare until/unless the event order flips. If you find the mechanical floor insufficient, manually call `memory_store` with tags `[session-state, precompact]` a few seconds before you expect compaction.

### Hook lookups run slowly

A lookup that reaches the running server takes about a second. Two things make one slow:

- **Cold start.** The server lazy-loads the 384-dim model on its first search after the container starts, so the first lookup takes several seconds longer. If the container is frequently recreated (e.g. in CI), pre-download the model by running the command below at container start.
- **The fallback.** When the hook cannot ask the server it loads the model in its own process, on every lookup. Check that the server answers inside the container: `docker exec johnny-five python -c "import urllib.request as u; print(u.urlopen(u.Request('http://127.0.0.1:8787/mcp', data=b'{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\"}', headers={'Content-Type':'application/json','Accept':'application/json, text/event-stream'})).status)"` should print `200`. If the server listens on another port, set `J5_SERVER_URL`.

Pre-download: `docker exec johnny-five python -c "from claude_memory.embeddings.encoder import get_encoder; get_encoder('all-MiniLM-L6-v2').encode('warmup')"` at container start.

### A hook reports `node: not found`

The Tier 3 and 4 hooks run on Node, and the shell the client starts them in has none on its PATH. Install Node 18 or newer, or add its folder to the PATH the client starts with. Until then those hooks do nothing; they do not block the prompt or the tool call.

### "Module 'vec0' not found" when inspecting the DB with `sqlite3`

The `memories_vec` table uses the sqlite-vec extension. Plain `sqlite3` without the extension loaded can't query it. The `memories` table (the one you actually care about) is a regular SQLite table and queryable without the extension. Or run queries inside the container where the extension is already loaded.

### UserPromptSubmit hook triggers on messages that aren't really corrections

The regex is deliberately conservative — a false positive costs one cheap `memory_search`. If you want to tighten it, edit `SIGNALS` in `~/.claude/hooks/user-prompt-correction.js`. Suggested stricter patterns: require an exclamation, require the correction signal at the start of the message, or require multi-word signals only.

### Container name conflict after recreate

```
docker: Error response from daemon: Conflict. The container name "/johnny-five" is already in use
```
Stop and inspect `docker ps -a`, Compose ownership, mounts, and logs. Do not delete or create containers until you have confirmed which existing service owns port 8787 and the `johnny-five-data` mount.

---

## FAQ

**Does the hybrid keyword-boost signal (κ) cost me anything?**
Very little. It compares words in memory for the candidates already found. `memory_search` also looks up how rare each word of the query is, one short full-text count per word: about 1 ms for a sentence and 13 ms for a 3,000-character query, on a database of 11,000 memories.

**Can I run multiple projects' memories in one johnny-five instance?**
Yes. Every store/search/recall accepts `project_dir` as a scope. Hooks resolve it to the repository's main checkout (see [How hooks choose `project_dir`](#how-hooks-choose-project_dir)). One canonical container serves every project.

**Do clients auto-restart johnny-five if the container dies?**
No client hook starts or creates the service. Docker Compose owns lifecycle; inspect failures before restarting only the existing canonical service.

**Which MCP transport should I use?**
Either HTTP transport on port 8787 — one process serves both against the same shared database, so you are not choosing between them. Prefer **Streamable HTTP** (`http://localhost:8787/mcp`) for anything new; it is the current MCP standard. Use **SSE** (`http://localhost:8787/sse/`, trailing slash required) for clients that don't speak it yet, including Claude Code's `{"type": "sse"}` config and the Codex supergateway bridge — the MCP spec deprecated SSE in its 2025-03-26 revision, but this server keeps serving it. An embedded stdio process is safe only with an isolated database path and no connection to `/data/memory.db`.

**My DB is at 5000 memories — is that too many?**
No. SQLite + the FTS5 + vec indexes handle hundreds of thousands of rows without issue. What can get slow is the model cold-start and per-call overhead from MCP marshaling. If *recall* feels slow, tune `MEMORY_WARM_DAYS` / `MEMORY_COLD_DAYS` down so the tier filters exclude more candidates.

**What happens if I lose `~/.claude/memory.db` or the named volume?**
If you had a backup, restore it. If not, you start fresh. Johnny-five intentionally has no cloud sync — if that's a requirement, add it yourself via a scheduled `sqlite3 .backup` into a dropbox/S3-synced directory.

**Can johnny-five call an LLM to rerank results?**
Not currently. The retrieval pipeline is: embed → vector search + FTS5 search → multi-signal score + keyword boost → return. There's no LLM in the loop. If you want LLM-rerank (à la mempalace's optional reranker), the `rerank` function in `src/claude_memory/retrieval/reranker.py` is the right extension point.
