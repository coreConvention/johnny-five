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
# a hook, whatever the variable says.
IFS= read -r -d '' J5_SERVER_TOOL_PY <<'J5PY'
import http.client as _j5_http, json as _j5_json, os as _j5_os, time as _j5_time
import urllib.parse as _j5_urlparse

# For the whole exchange, not for each read: an answer that trickles in must
# not hold a hook for as long as it lasts.
_J5_SERVER_SECONDS = 5.0
_J5_ANSWER_LIMIT = 16 * 1024 * 1024
# What a real result of each tool contains. Anything else is not a result,
# however well-formed, and must not be taken for "nothing found".
_J5_RESULT_KEY = {"memory_search": "results", "memory_recall": "results", "memory_store": "memory_id"}

class _J5NotAsked(Exception):
    """Nothing was sent to the server, so nothing can have happened there."""

def _j5_ask_server(name, arguments):
    address = _j5_urlparse.urlsplit(_j5_os.environ.get("J5_SERVER_URL") or "http://127.0.0.1:8787/mcp")
    if address.scheme != "http" or address.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise _J5NotAsked("not a loopback address")
    try:
        port = address.port or 80
    except ValueError:
        raise _J5NotAsked("not a usable port")
    host = "127.0.0.1" if address.hostname == "localhost" else address.hostname
    deadline = _j5_time.monotonic() + _J5_SERVER_SECONDS
    # A plain connection to this host and port. It follows no redirect and
    # uses no proxy, so the request cannot end up anywhere else.
    connection = _j5_http.HTTPConnection(host, port, timeout=_J5_SERVER_SECONDS)
    try:
        try:
            connection.connect()
        except OSError as error:
            raise _J5NotAsked(str(error))
        connection.request(
            "POST",
            address.path or "/",
            body=_j5_json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                # The server checks arguments against the tool's schema, where
                # a value that is not given is absent, never null.
                "params": {"name": name, "arguments": {k: v for k, v in arguments.items() if v is not None}},
            }).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        )
        # Kept because the connection lets go of its socket once the answer
        # says it is the last one on this connection, while reads still go
        # through it.
        sock = connection.sock
        sock.settimeout(max(deadline - _j5_time.monotonic(), 0.001))
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("HTTP %d" % response.status)
        received = bytearray()
        # The answer closes itself, and the socket with it, once it has been
        # read to the end.
        while not response.isclosed():
            left = deadline - _j5_time.monotonic()
            if left <= 0:
                raise TimeoutError("the answer took too long")
            sock.settimeout(left)
            chunk = response.read1(65536)
            if not chunk:
                break
            received += chunk
            if len(received) > _J5_ANSWER_LIMIT:
                raise RuntimeError("the answer is too large")
    finally:
        connection.close()
    raw = received.decode("utf-8")
    # The endpoint answers as plain JSON or as one server-sent event.
    if not raw.lstrip().startswith("{"):
        raw = "\n".join(line[5:].strip() for line in raw.splitlines() if line.startswith("data:"))
    result = _j5_json.loads(raw)["result"]
    if result.get("isError"):
        raise RuntimeError("the server reported an error")
    value = _j5_json.loads(result["content"][0]["text"])
    # The server answers a failed tool with {"error": ...} in place of a result.
    if not isinstance(value, dict) or "error" in value:
        raise RuntimeError("the tool failed: %r" % (value,))
    key = _J5_RESULT_KEY.get(name)
    if key is not None and (key not in value or (key == "results" and not isinstance(value[key], list))):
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
