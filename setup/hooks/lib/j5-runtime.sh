#!/usr/bin/env bash

# Shared runtime primitives for hooks deployed under either Claude or Codex.
# Hook state intentionally follows the deployed script directory.

J5_HOOKS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." 2>/dev/null && pwd)"
J5_STATE_DIR="$J5_HOOKS_DIR/state"
J5_PAYLOAD=""
J5_CONTAINER_DIAGNOSTIC=""

# Compose services that share the johnny-five name but are not memory servers,
# as a grep -E alternation. Keep in step with the container_name values in
# docker-compose.yml; tests/test_hook_contracts.py enforces that.
J5_KNOWN_SIBLINGS="johnny-five-dashboard"

# Python that every hook puts in front of the script it pipes into the
# container. It gives that script j5_tool(), which asks the memory server that
# is already running there, on the container's own loopback address. The server
# has the embedding model loaded; a tool called in the hook's own process has to
# load it first, which took 6 to 7 seconds on every lookup (issue #68). When the
# server cannot be asked, for any reason, j5_tool() calls the tool in-process as
# the hooks did before, so a hook never goes silent over it. A write is the
# exception: see j5_tool() below.
#
# J5_SERVER_URL overrides the address, for a server on another port. Only a
# loopback address is ever used: memory text does not leave the machine through
# a hook, whatever the variable says. The server gets 5 seconds for the whole
# exchange; J5_SERVER_TIMEOUT in the container's environment changes that.
IFS= read -r -d '' J5_SERVER_TOOL_PY <<'J5PY'
import http.client as _j5_http, json as _j5_json, os as _j5_os, threading as _j5_threading
import urllib.parse as _j5_urlparse

_J5_ANSWER_LIMIT = 16 * 1024 * 1024

class _J5NotAsked(Exception):
    """Nothing was sent to the server, so nothing can have happened there."""

def _j5_seconds():
    # For the whole exchange: connecting, sending, and the complete answer.
    try:
        return min(max(float(_j5_os.environ.get("J5_SERVER_TIMEOUT") or 5.0), 0.1), 60.0)
    except ValueError:
        return 5.0

def _j5_exchange(host, port, path, body, seconds, state, gate):
    """Runs in its own thread, which the caller stops waiting for at the time limit."""
    try:
        # A plain connection to this host and port. It follows no redirect
        # and uses no proxy, so the request cannot end up anywhere else.
        connection = _j5_http.HTTPConnection(host, port, timeout=seconds)
        try:
            try:
                connection.connect()
            except OSError as error:
                raise _J5NotAsked(str(error))
            with gate:
                if state.get("abandoned"):
                    raise _J5NotAsked("gave up before anything was sent")
                state["sent"] = True
            connection.request("POST", path, body=body, headers={
                "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            })
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError("HTTP %d" % response.status)
            answer = response.read(_J5_ANSWER_LIMIT + 1)
            if len(answer) > _J5_ANSWER_LIMIT:
                raise RuntimeError("the answer is too large")
            state["answer"] = answer
        finally:
            connection.close()
    except BaseException as error:
        state["error"] = error

def _j5_text(value):
    return value is None or isinstance(value, str)

def _j5_number(value):
    # A number a hook can print with two decimals. Scoring weights have no
    # upper limit, so neither has a score: the one thing turned away is an
    # integer too large to format as a float.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        float(value)
    except OverflowError:
        return False
    return True

def _j5_is_result(name, value):
    """Whether `value` is what tool `name` returns, down to the fields a hook reads.

    The server answers a failed tool with {"error": ...} in place of a result,
    and anything else that is well-formed but not a result must not be taken
    for "nothing found" or reach the code that prints rows.
    """
    if not isinstance(value, dict) or "error" in value:
        return False
    if name in ("memory_search", "memory_recall"):
        rows = value.get("results")
        if not isinstance(rows, list):
            return False
        for row in rows:
            if not isinstance(row, dict):
                return False
            if not all(_j5_text(row.get(key)) for key in ("id", "content", "type", "created_at", "updated_at")):
                return False
            # A hook compares and formats these as numbers. It has a default
            # for one that is left out, and none for one that is null.
            if not all(_j5_number(row[key]) for key in ("score", "semantic_score", "lexical_score") if key in row):
                return False
            # Tags are looked up in sets, so each must be text.
            tags = row.get("tags")
            if not (tags is None or (isinstance(tags, list) and all(isinstance(tag, str) for tag in tags))):
                return False
        return True
    if name == "memory_store":
        return isinstance(value.get("memory_id"), str) and value["memory_id"] != ""
    return True

def _j5_ask_server(name, arguments):
    address = _j5_urlparse.urlsplit(_j5_os.environ.get("J5_SERVER_URL") or "http://127.0.0.1:8787/mcp")
    if address.scheme != "http" or address.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise _J5NotAsked("not a loopback address")
    try:
        port = address.port or 80
    except ValueError:
        raise _J5NotAsked("not a usable port")
    body = _j5_json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        # The server checks arguments against the tool's schema, where a value
        # that is not given is absent, never null.
        "params": {"name": name, "arguments": {k: v for k, v in arguments.items() if v is not None}},
    }).encode("utf-8")
    seconds = _j5_seconds()
    state, gate = {}, _j5_threading.Lock()
    worker = _j5_threading.Thread(
        target=_j5_exchange,
        args=("127.0.0.1" if address.hostname == "localhost" else address.hostname, port, address.path or "/", body, seconds, state, gate),
        daemon=True,
    )
    worker.start()
    # A time limit on each read would let an answer that trickles in hold the
    # hook for as long as it lasts, so the limit is on the thread as a whole.
    # Left behind, the thread ends with this process.
    worker.join(seconds)
    if worker.is_alive():
        with gate:
            state["abandoned"] = True
            sent = state.get("sent")
        if not sent:
            raise _J5NotAsked("no connection within the time allowed")
        raise TimeoutError("no complete answer within the time allowed")
    if "error" in state:
        raise state["error"]
    raw = state["answer"].decode("utf-8")
    # The endpoint answers as plain JSON or as one server-sent event.
    if not raw.lstrip().startswith("{"):
        raw = "\n".join(line[5:].strip() for line in raw.splitlines() if line.startswith("data:"))
    result = _j5_json.loads(raw)["result"]
    if result.get("isError"):
        raise RuntimeError("the server reported an error")
    value = _j5_json.loads(result["content"][0]["text"])
    if not _j5_is_result(name, value):
        raise RuntimeError("not a result of %s" % name)
    return value

async def j5_tool(name, arguments, in_process, repeatable=True):
    """The result of tool `name`: from the running server, else from `in_process`.

    A lookup can always be made again, so any failure on the server path ends
    in the in-process call. A write (`repeatable=False`) is made in-process
    only when the server was never sent it. Once it has been sent, nobody
    knows whether the server acted, and the failure is raised for the caller
    to settle.
    """
    try:
        return _j5_ask_server(name, arguments)
    except _J5NotAsked:
        pass
    except Exception as error:
        if not repeatable:
            raise RuntimeError("the memory server did not confirm %s (%s)" % (name, error))
    return await in_process(**arguments)
J5PY

j5_load_payload() {
    J5_PAYLOAD="$(cat)"
}

# Host-side Python helpers run with -I. The hooks run inside the session's
# project, and without it Python puts that folder first on its import path, so
# a file there named like a standard module would be imported in place of the
# real one (issue #69). -I also ignores the PYTHON* variables, so a helper that
# handles text reads and writes bytes as UTF-8 itself.
j5_payload_fields() {
    printf '%s' "$J5_PAYLOAD" | python -I -c '
import json, sys

try:
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
    values = []
    for field in sys.argv[1:]:
        value = payload
        for part in field.split("."):
            value = value.get(part, "") if isinstance(value, dict) else ""
        if isinstance(value, (dict, list)):
            value = json.dumps(value, separators=(",", ":"))
        values.append(str(value or ""))
    sys.stdout.buffer.write(("\x1f".join(values) + "\n").encode("utf-8", "replace"))
except Exception:
    sys.stdout.buffer.write(b"\n")
' "$@" 2>/dev/null
}

# git for the repository that contains a given directory. An inherited GIT_DIR
# or GIT_WORK_TREE would make git ignore -C and answer for another repository.
j5_git() {
    (
        unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR
        git "$@"
    )
}

# The directory the session works in: the payload cwd when it names an
# existing directory, else the hook's own working directory. A malformed or
# stale payload must never become a memory scope.
j5_session_cwd() {
    if [ -n "$1" ] && [ -d "$1" ]; then
        printf '%s' "$1"
    else
        pwd
    fi
}

# The project_dir a hook scopes Johnny-Five calls to. The server matches scope
# by exact (case- and slash-folded) path, so every checkout of one repository
# has to report the same directory. Otherwise a session in a git worktree sees
# none of its repository's memories (issue #38). In order:
#   1. J5_PROJECT_DIR when set, verbatim. A separate clone has its own git
#      common dir, so this override is the only way to share a scope with it.
#   2. Inside a git repository, the main checkout: the parent of the absolute
#      git common dir. A linked worktree, the main checkout and any
#      subdirectory of either all resolve to the same answer.
#   3. Otherwise the session directory itself.
j5_project_cwd() {
    if [ -n "${J5_PROJECT_DIR:-}" ]; then
        printf '%s' "$J5_PROJECT_DIR"
        return 0
    fi

    local session_dir common_dir main_checkout
    session_dir="$(j5_session_cwd "$1")"
    # Git before 2.31 does not know --path-format and echoes it back as an
    # extra line, which the single-line check below rejects.
    common_dir="$(j5_git -C "$session_dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"
    case "$common_dir" in
        *$'\n'*) ;;
        */.git | *\\.git)
            main_checkout="${common_dir%?.git}"
            if [ -d "$main_checkout" ]; then
                printf '%s' "$main_checkout"
                return 0
            fi
            ;;
    esac
    printf '%s' "$session_dir"
}

# What a checkout on a topic branch is working on, as text for a recall query:
# the branch name, then the subjects of its last few commits. Merge commits are
# left out because their subjects describe the merge, not the work. Prints
# nothing on the default branch, on a detached HEAD and outside a repository:
# none of those says what the session is about to do.
j5_topic_branch_context() {
    local dir="$1" branch default subjects
    branch="$(j5_git -C "$dir" symbolic-ref --quiet --short HEAD 2>/dev/null)" || return 0
    # The two conventional default names are settled without another git call:
    # each one costs a process start, which is slow on Windows (issue #42).
    case "$branch" in
        "" | main | master) return 0 ;;
    esac
    # origin/HEAD names the default branch of a clone that calls it something else.
    default="$(j5_git -C "$dir" symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null)"
    [ "$branch" = "${default#origin/}" ] && return 0
    subjects="$(j5_git -C "$dir" log -n 3 --no-merges --format=%s 2>/dev/null)"
    subjects=${subjects//$'\n'/ }
    printf '%s' "$branch${subjects:+ $subjects}"
}

j5_state_dir() {
    mkdir -p "$J5_STATE_DIR" 2>/dev/null
    printf '%s' "$J5_STATE_DIR"
}

j5_require_canonical_container() {
    local running j5_like canonical_count j5_like_count
    running="$(docker ps --format "{{.Names}}" 2>/dev/null)"
    # The hazard is a second memory server on the same database, such as a
    # WSL-spawned orphan beside the compose service. Known non-server siblings
    # like the dashboard are not that hazard, so they never count (#35).
    j5_like="$(printf '%s\n' "$running" | grep -Evx "$J5_KNOWN_SIBLINGS" | grep -Ei 'johnny[-_]five')"
    canonical_count="$(printf '%s\n' "$j5_like" | grep -c '^johnny-five$')"
    j5_like_count="$(printf '%s\n' "$j5_like" | grep -c .)"

    if [ "$canonical_count" -eq 1 ] && [ "$j5_like_count" -eq 1 ]; then
        return 0
    fi

    if [ "$canonical_count" -eq 0 ] && [ "$j5_like_count" -eq 0 ]; then
        J5_CONTAINER_DIAGNOSTIC="canonical johnny-five container is not running"
    elif [ "$canonical_count" -eq 0 ]; then
        J5_CONTAINER_DIAGNOSTIC="a non-canonical Johnny-Five-like container is running ($(printf '%s' "$j5_like" | tr '\n' ' ')); refusing to attach"
    else
        J5_CONTAINER_DIAGNOSTIC="multiple Johnny-Five-like containers are running ($(printf '%s' "$j5_like" | tr '\n' ' ')); refusing to attach"
    fi
    return 1
}

j5_emit_context() {
    python -I -c '
import json, sys
print(json.dumps({
    "hookSpecificOutput": {
        "hookEventName": sys.argv[1],
        "additionalContext": sys.argv[2],
    }
}), end="")
' "$1" "$2"
}
