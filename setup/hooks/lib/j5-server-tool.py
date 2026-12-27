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
