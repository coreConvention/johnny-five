#!/usr/bin/env bash
# precompact-enforce.sh
# Command-type PreCompact hook. Fires AFTER the prompt-type hook that
# instructs Claude to save session-state.
#
# Behavior:
#   - Queries johnny-five for a session-state memory <120s old for this project.
#   - If found: allow compaction, no action.
#   - If missing: write a mechanical floor summary (branch, cwd, recent files)
#     so the next session has SOMETHING to resume from. Never blocks compaction.
#
# Rationale: blocking risks user lockout if johnny-five is down or the model's
# save is slow. Mechanical floor captures ~80% of the value; model-authored
# rich summary remains preferred when it happens.
#
# Invariant: stdout MUST be a single valid JSON object. Stderr is free-form.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/j5-runtime.sh
source "$SCRIPT_DIR/lib/j5-runtime.sh"
j5_load_payload
parsed="$(j5_payload_fields cwd session_id trigger)"
IFS=$'\x1f' read -r PAYLOAD_CWD SID TRIGGER <<< "$parsed"
SESSION_CWD="$(j5_session_cwd "$PAYLOAD_CWD")"
CWD="$(j5_project_cwd "$PAYLOAD_CWD")"
export NB_CWD="$CWD"
export NB_SESSION_CWD="$SESSION_CWD"
export NB_SID="$SID"

# Collect cheap git context (runs on host, not in container). It comes from the
# session's own checkout: in a linked worktree the project scope is the main
# checkout, but the branch and pending changes belong to the worktree.
export NB_BRANCH="$(j5_git -C "$SESSION_CWD" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
export NB_RECENT="$(j5_git -C "$SESSION_CWD" status --porcelain 2>/dev/null | head -10 | tr '\n' '|' || echo '')"

if ! j5_require_canonical_container; then
  j5_emit_context "PreCompact" "precompact-enforce: $J5_CONTAINER_DIAGNOSTIC. Compaction proceeds without a memory floor; restore SSE and start a fresh task."
  exit 0
fi

# Ask johnny-five: do we already have a recent session-state? If not, write a floor.
# Python inside the container always emits valid JSON on stdout (try/except-wrapped).
# With a runtime library that predates the server path, call the tool in this
# process as before.
: "${J5_SERVER_TOOL_PY:=async def j5_tool(name, arguments, in_process, repeatable=True): return await in_process(**arguments)}"

IFS= read -r -d '' HOOK_PY <<'PYEOF'
import asyncio, inspect, json, os, sys
from datetime import datetime, timedelta, timezone

def emit(payload):
    sys.stdout.write(json.dumps(payload))
    sys.stdout.flush()

def floor_is_stored(stamp):
    """Whether the floor this run made is in the database.

    Read straight from the database: exact, with no model to load and nothing
    counted as read. `stamp` is this run's written_at_utc, which no other
    memory carries, so a floor left by another session is not taken for this
    one. Every row is looked at, live or archived, because a checkpoint that
    another session stores a moment later archives this one.
    """
    from claude_memory.config import get_settings
    from claude_memory.db.connection import get_connection
    settings = get_settings()
    conn = get_connection(settings.resolve_db_path(), settings.embedding_dim)
    try:
        found = conn.execute("SELECT 1 FROM memories WHERE instr(content, ?) > 0 LIMIT 1", (stamp,)).fetchone()
    finally:
        conn.close()
    return found is not None

def not_a_use(tool, arguments):
    """`arguments`, plus the mark that this read is not a use of the memories.

    Nobody asked for the rows a hook lists. Counted as used, they ranked higher
    and were listed again at every start (issue #61). The container is rebuilt
    separately from this hook, so an older server gets the call it knows: its
    tools, which are the ones imported here, do not accept the parameter.
    """
    if 'record_access' in inspect.signature(tool).parameters:
        return {**arguments, "record_access": False}
    return arguments

async def main():
    cwd = os.environ.get('NB_CWD', '') or ''
    session_cwd = os.environ.get('NB_SESSION_CWD', '') or cwd
    sid = os.environ.get('NB_SID', '') or None
    branch = os.environ.get('NB_BRANCH', 'unknown')
    recent = os.environ.get('NB_RECENT', '')
    try:
        from claude_memory.mcp import tools
    except Exception as e:
        emit({"continue": True, "hookSpecificOutput": {"hookEventName": "PreCompact", "additionalContext": f"precompact-enforce: could not import claude_memory ({e}). Compaction proceeds without enforcement."}})
        return

    # Check for a session-state memory stored in the last 120 seconds
    recent_save_found = False
    try:
        recall = await j5_tool(
            "memory_recall",
            not_a_use(tools.tool_memory_recall, {"project_dir": cwd, "initial_context": 'session-state precompact', "top_k": 10}),
            tools.tool_memory_recall,
        )
        now = datetime.now(timezone.utc)
        for r in recall.get('results', []) or []:
            tags = r.get('tags') or []
            if 'session-state' in tags and 'precompact' in tags:
                ca = r.get('created_at') or r.get('updated_at') or ''
                try:
                    ts = datetime.fromisoformat(ca.replace('Z', '+00:00'))
                    if now - ts < timedelta(seconds=120):
                        recent_save_found = True
                        break
                except Exception:
                    continue
    except Exception as e:
        # Recall failed — proceed to write floor as if nothing was saved.
        emit({"continue": True, "hookSpecificOutput": {"hookEventName": "PreCompact", "additionalContext": f"precompact-enforce: recall check failed ({e}). Compaction proceeds; next session may lack state."}})
        return

    if recent_save_found:
        # Model already complied with the prompt-type hook. Nothing to do.
        emit({"continue": True})
        return

    # Write mechanical floor
    recent_files = [line for line in recent.split('|') if line.strip()]
    stamp = datetime.now(timezone.utc).isoformat()
    # "cwd" records the checkout the session worked in, so a reader can tell
    # which worktree this floor came from. The memory itself is stored under
    # the project scope (NB_CWD), which every checkout of the repo shares.
    floor = {
        "prompt_file": None,
        "branch": branch,
        "cwd": session_cwd,
        "current_step": "MECHANICAL FLOOR \u2014 hook wrote this because model did not store a rich session-state before compaction",
        "completed_steps": [],
        "blockers": ["Model-authored summary missing; re-read this memory plus CLAUDE.md plus any open plan file to reconstruct context"],
        "runtime_ports": {},
        "active_decisions": [],
        "next_action": "Read CLAUDE.md, inspect git log/status, ask user for task context if unclear",
        "recent_git_status": recent_files,
        "written_by": "precompact-enforce.sh",
        "written_at_utc": stamp,
    }
    store = {
        "content": json.dumps(floor, indent=2),
        "type": 'project',
        "tags": ['session-state', 'precompact', 'mechanical-floor'],
        "importance": 7.0,
        "project_dir": cwd,
        "source_session": sid,
        "metadata": {"floor": True, "branch": branch},
    }
    try:
        try:
            await j5_tool("memory_store", store, tools.tool_memory_store, repeatable=False)
        except Exception:
            # The server was sent the floor and did not confirm it. It may have
            # stored it all the same, so look before writing again.
            #
            # A session must always have a floor to resume from, so the floor
            # is written here whenever the look does not find it. That leaves
            # two ways to end with two floors, both of them cases where this
            # process cannot know better: the server's own write lands after
            # the look, or the look itself cannot be made because the database
            # cannot be read. The engine then keeps the newer floor live and
            # archives the other, which is what it does with every repeated
            # snapshot.
            try:
                already = floor_is_stored(stamp)
            except Exception:
                already = False
            if not already:
                await tools.tool_memory_store(**store)
        emit({
            "continue": True,
            "hookSpecificOutput": {
                "hookEventName": "PreCompact",
                "additionalContext": "precompact-enforce wrote a mechanical session-state floor to johnny-five (model did not produce a rich summary). Next session's SessionStart hook will surface it.",
            },
        })
    except Exception as e:
        emit({
            "continue": True,
            "hookSpecificOutput": {
                "hookEventName": "PreCompact",
                "additionalContext": f"precompact-enforce: store failed ({e}). Compaction proceeds without a floor.",
            },
        })

asyncio.run(main())
PYEOF

output="$(docker exec -i -e NB_CWD -e NB_SESSION_CWD -e NB_SID -e NB_BRANCH -e NB_RECENT -e J5_SERVER_URL johnny-five python - <<< "$J5_SERVER_TOOL_PY
$HOOK_PY" 2>/dev/null)"

exit_code=$?

if [ $exit_code -eq 0 ] && [ -n "$output" ]; then
  printf '%s' "$output"
else
  # Docker unreachable or container stopped
  printf '%s' '{"continue": true, "hookSpecificOutput": {"hookEventName": "PreCompact", "additionalContext": "precompact-enforce: johnny-five container unreachable. Compaction proceeds without enforcement. Start the container: docker start johnny-five"}}'
fi
