#!/usr/bin/env bash
# session-start-recall.sh
# Command-type SessionStart hook. Replaces the old advisory session-start-memory.sh.
#
# Behavior:
#   - Queries johnny-five for: the latest session-state memory, top lessons,
#     user preferences, top project memories (all scoped to current project_dir).
#   - Ranks them against the work in hand: the opening of that session-state,
#     else the topic branch and its last commit subjects, else no query text.
#   - Leaves older session checkpoints out of the sections; the newest one is
#     already printed in full.
#   - Formats them into a Markdown block.
#   - Emits as hookSpecificOutput.additionalContext so Claude sees it as
#     part of session-start context — no tool call required from the model.
#
# Rationale: the old approach depended on the model remembering to call
# memory_recall. This script does it mechanically, so recall happens even
# when the model is distracted or post-compaction.
#
# Invariant: stdout MUST be a single valid JSON object. Stderr is free-form.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/j5-runtime.sh
source "$SCRIPT_DIR/lib/j5-runtime.sh"

j5_load_payload
parsed="$(j5_payload_fields cwd session_id)"
IFS=$'\x1f' read -r PAYLOAD_CWD SID <<< "$parsed"
CWD="$(j5_project_cwd "$PAYLOAD_CWD")"
export NB_CWD="$CWD"

# A linked worktree shares its scope, session-state included, with every other
# checkout of the repository. Name this session's own checkout so the reader
# can tell whether a recalled session-state is theirs. Git itself says whether
# this is a linked worktree: its own git dir differs from the common one. Git
# before 2.31 echoes --path-format back as a first line; treat that as unknown.
WORKTREE_INFO="$(j5_git -C "$(j5_session_cwd "$PAYLOAD_CWD")" rev-parse --path-format=absolute --git-dir --git-common-dir --show-toplevel 2>/dev/null)"
case "$WORKTREE_INFO" in --*) WORKTREE_INFO="" ;; esac
{ read -r OWN_GIT_DIR; read -r COMMON_GIT_DIR; read -r SESSION_ROOT; } <<< "$WORKTREE_INFO"
if [ -n "$SESSION_ROOT" ] && [ "$OWN_GIT_DIR" != "$COMMON_GIT_DIR" ]; then
  export NB_SESSION_ROOT="$SESSION_ROOT"
fi

# The recall query falls back to this when the scope has no session-state. It
# comes from the session's own checkout: the branch belongs to the worktree,
# not to the main checkout that names the scope.
export NB_BRANCH_CONTEXT="$(j5_topic_branch_context "$(j5_session_cwd "$PAYLOAD_CWD")")"

if ! j5_require_canonical_container; then
  j5_emit_context "SessionStart" "session-start-recall: $J5_CONTAINER_DIAGNOSTIC. Restore the canonical SSE service, then start a fresh task to reload MCP tools."
  exit 0
fi

# With a runtime library that predates the server path, call the tool in this
# process as before.
: "${J5_SERVER_TOOL_PY:=async def j5_tool(name, arguments, in_process, repeatable=True): return await in_process(**arguments)}"

IFS= read -r -d '' HOOK_PY <<'PYEOF'
import asyncio, inspect, json, os, sys
from datetime import datetime, timezone

def emit(context_str):
    sys.stdout.write(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context_str,
        }
    }))
    sys.stdout.flush()

# The opening of a session-state names the work; the step-by-step detail after
# it dilutes the match. Replayed for issue #60, a head of 800 characters or
# more brought back more stale memories on the scopes with recent work.
QUERY_HEAD_CHARS = 300

def query_head(text):
    words = ' '.join((text or '').split())
    if len(words) <= QUERY_HEAD_CHARS:
        return words
    return words[:QUERY_HEAD_CHARS].rsplit(' ', 1)[0]

# A `project` row with one of these tags is a session checkpoint. The newest
# is printed in full under "Last session-state"; the others are older versions
# of the same thing, and they are what a session-state query matches best, so
# they stay out of the sections (issue #63). The set mirrors
# claude_memory.db.queries.SESSION_STATE_TAGS; it is spelled out because this
# hook also runs against servers that predate that name.
CHECKPOINT_TAGS = frozenset(('session-state', 'precompact', 'kind:session-state'))

# The sections print 11 rows at most. Recall is asked for more because the
# checkpoints it returns are skipped and the rest arrive in no fixed mix of
# types. What matches the work in hand is mostly project memories and lessons,
# so preferences come late: on a mature database the third one was at place 83,
# and 160 was the smallest count tried that left room behind it (issue #79).
RECALL_ROWS = 160

# For a server that predates record_access. It counts every row it returns as
# used, so asking it for more would make issue #61 worse. Replayed for issue
# #63, 40 filled every section there.
OLDER_SERVER_ROWS = 40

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
    session_root = os.environ.get('NB_SESSION_ROOT', '') or ''
    branch_context = os.environ.get('NB_BRANCH_CONTEXT', '') or ''
    try:
        from claude_memory.mcp import tools
    except Exception as e:
        emit(f"session-start-recall: could not import claude_memory ({e}). Call memory_recall manually if needed.")
        return

    # Resume block: direct lookup of the newest session-state, independent of
    # recall ranking. state is one of found / none / unavailable / error. It
    # runs before recall because its opening is also the recall query.
    session_state = None
    state = 'none'
    state_detail = ''
    try:
        from claude_memory.db import queries
        from claude_memory.db.connection import get_connection
        from claude_memory.config import get_settings
        if getattr(queries, 'get_latest_session_state', None) is None:
            state = 'unavailable'
        else:
            settings = get_settings()
            conn = get_connection(settings.resolve_db_path(), settings.embedding_dim)
            try:
                row = queries.get_latest_session_state(conn, cwd)
            finally:
                conn.close()
            if row is not None:
                session_state = dict(row)
                try:
                    session_state['tags'] = json.loads(session_state.get('tags') or '[]')
                except (ValueError, TypeError):
                    session_state['tags'] = []
                state = 'found'
    except Exception as e:
        state = 'error'
        state_detail = str(e)

    # Recall query: what the session is about to work on, from the first of
    # these that exists. (1) The opening of the newest session-state. (2) On a
    # topic branch, its name and last commit subjects. (3) Nothing, which
    # loads the always-load set only. A fixed phrase here described the hook
    # instead, so it matched memories about sessions, the same ones at every
    # start (issue #60).
    initial_context = ''
    if session_state is not None:
        initial_context = query_head(session_state.get('content'))
    if not initial_context:
        initial_context = query_head(branch_context)

    question = not_a_use(tools.tool_memory_recall, {"project_dir": cwd, "initial_context": initial_context, "top_k": RECALL_ROWS})
    if 'record_access' not in question:
        question["top_k"] = OLDER_SERVER_ROWS

    try:
        result = await j5_tool("memory_recall", question, tools.tool_memory_recall)
    except Exception as e:
        emit(f"session-start-recall: memory_recall failed ({e}). Call it manually with project_dir='{cwd}'.")
        return

    results = result.get('results') or []
    if not results:
        emit(f"session-start-recall: johnny-five reachable but no memories for project_dir={cwd!r} yet. Store insights as you learn them.")
        return

    # Categorise top memories by role. Only a `project` row can be a
    # checkpoint: durable lessons and preferences carry the same tags and
    # are never skipped for them.
    lessons = []
    preferences = []
    projects = []
    for r in results:
        tags = r.get('tags') or []
        t = r.get('type', '')
        if session_state is not None and r.get('id') == session_state.get('id'):
            continue
        if t == 'lesson' and len(lessons) < 5:
            lessons.append(r)
        elif t in ('user', 'feedback') and len(preferences) < 3:
            preferences.append(r)
        elif t == 'project' and len(projects) < 3 and not CHECKPOINT_TAGS.intersection(tags):
            projects.append(r)

    lines = ["# Resume Context (auto-recalled by session-start-recall hook)", ""]
    shown = len(projects) + len(lessons) + len(preferences)
    lines.append(f"Scoped to `project_dir={cwd}`. {shown} memories shown below, of {len(results)} recalled.")
    if session_root:
        lines.append(f"This session runs in the git worktree `{session_root}`, which shares this project's memories; pass the project_dir above on manual memory calls.")

    if state == 'found':
        raw_created = session_state.get('created_at') or '?'
        try:
            parsed = datetime.fromisoformat(raw_created)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            created = parsed.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        except (ValueError, OverflowError, TypeError):
            created = raw_created
        content = session_state.get('content') or ''
        preview = content[:800]
        if len(content) > 800:
            preview += "\n... [truncated; full content via memory_recall tag=session-state]"
        lines.append("")
        lines.append(f"## Last session-state  ({created}, importance {session_state.get('importance', '?')})")
        lines.append("```")
        lines.append(preview)
        lines.append("```")
        floor_tag = 'mechanical-floor' in (session_state.get('tags') or [])
        if floor_tag:
            lines.append("")
            lines.append("> NOTE: this session-state was written by precompact-enforce (mechanical floor), not by the model. Inspect git log/status and any open plan file to reconstruct richer context.")
        if session_root:
            lines.append("")
            lines.append("> NOTE: every checkout of this project shares one session-state, so this one may come from another worktree. Compare its branch and cwd with this session before resuming from it.")
    else:
        lines.append("")
        lines.append("## Last session-state")
        if state == 'unavailable':
            lines.append("Unavailable: the running johnny-five server predates get_latest_session_state. Rebuild the image and recreate the container.")
        elif state == 'error':
            lines.append(f"Lookup failed ({state_detail}). Call memory_search with tags=['session-state'] manually.")
        else:
            lines.append("No session-state memory is recorded for this project_dir yet.")

    if projects:
        lines.append("")
        # Ranked by relevance to the recall query; nothing orders them by date.
        lines.append("## Top project memories")
        for p in projects:
            preview = (p.get('content') or '')[:240].replace('\n', ' ').strip()
            lines.append(f"- {preview}")

    if lessons:
        lines.append("")
        lines.append("## Top lessons for this project")
        for l in lessons:
            preview = (l.get('content') or '')[:220].replace('\n', ' ').strip()
            lines.append(f"- {preview}")

    if preferences:
        lines.append("")
        lines.append("## User preferences / feedback")
        for p in preferences:
            preview = (p.get('content') or '')[:180].replace('\n', ' ').strip()
            lines.append(f"- {preview}")

    lines.append("")
    lines.append("(memory_recall was auto-invoked by the SessionStart hook. Use memory_search for specific queries; avoid re-calling memory_recall unless you need different scope.)")

    emit('\n'.join(lines))

asyncio.run(main())
PYEOF

output="$(docker exec -i -e NB_CWD -e NB_SESSION_ROOT -e NB_BRANCH_CONTEXT -e J5_SERVER_URL johnny-five python - <<< "$J5_SERVER_TOOL_PY
$HOOK_PY" 2>/dev/null)"

exit_code=$?

if [ $exit_code -eq 0 ] && [ -n "$output" ]; then
  printf '%s' "$output"
else
  j5_emit_context "SessionStart" "session-start-recall: docker exec against the canonical johnny-five container failed. Restore the SSE service, then start a fresh task to reload MCP tools."
fi
