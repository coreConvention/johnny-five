"""Hooks ask the memory server that is already running (issue #68).

Every hook lookup used to start a new Python process in the container that
loaded the embedding model before it could search. The hook Python now asks the
server over its Streamable HTTP endpoint on the loopback address, and calls the
tool in its own process, as before, only when that fails.

The Python each hook pipes to the container is executed in-process here, with a
stand-in for the server and with the in-process tools replaced by recorders.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from claude_memory import config
from claude_memory.db import connection as connection_module
from claude_memory.mcp import tools

from tests.conftest import _TEST_SCHEMA_SQL
from tests.hook_python import ELSEWHERE, StubMemoryServer, hook_python, server_tool_prelude

ROW: dict[str, Any] = {
    "id": "m1", "type": "lesson", "tags": [], "content": "FOUNDROW", "importance": 7.0,
    "score": 0.9, "semantic_score": 0.8, "lexical_score": 0.5,
    "created_at": "2026-11-03T09:30:00+00:00", "updated_at": "2026-11-03T09:30:00+00:00",
}


class InProcessTools:
    """Recorders in place of the tools a hook would otherwise call in its own process."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.results: dict[str, Any] = {
            "memory_search": {"results": [ROW]},
            "memory_recall": {"results": [ROW]},
            "memory_store": {"action": "inserted", "memory_id": "new"},
        }
        self.errors: dict[str, Exception] = {}
        for name in self.results:
            mp.setattr(tools, f"tool_{name}", self._recorder(name))

    def _recorder(self, name: str):
        async def call(**kwargs: Any) -> Any:
            self.calls.append((name, kwargs))
            if name in self.errors:
                raise self.errors[name]
            return self.results[name]
        return call

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


def _run(source: str, mp: pytest.MonkeyPatch, capsys: Any, env: dict[str, str]) -> str:
    for key, value in env.items():
        mp.setenv(key, value)
    capsys.readouterr()
    exec(compile(source, "hook-python", "exec"), {"__name__": "__main__"})
    return capsys.readouterr().out


def _context(out: str) -> str:
    return json.loads(out)["hookSpecificOutput"]["additionalContext"]


def _closed_port() -> int:
    with socket.socket() as probe:  # a loopback port nothing listens on
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture()
def server():
    with StubMemoryServer() as stub:
        stub.results = {
            "memory_search": {"results": [ROW]},
            "memory_recall": {"results": [ROW]},
            "memory_store": {"action": "inserted", "memory_id": "new"},
        }
        yield stub


@pytest.fixture()
def in_process(monkeypatch: pytest.MonkeyPatch) -> InProcessTools:
    return InProcessTools(monkeypatch)


@pytest.fixture()
def contacted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every host a connection is opened to. Only loopback ones are let through."""
    hosts: list[str] = []
    real = socket.create_connection

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        hosts.append(address[0])
        if address[0] not in ("127.0.0.1", "::1", "localhost"):
            raise OSError("a test tried to leave the machine")
        return real(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", create_connection)
    return hosts


# One row per hook block that looks memories up with a plain tool call. The
# session-start block also reads the database directly and is covered in
# test_session_start_render.py.
LOOKUPS: list[tuple[tuple[str, str], dict[str, str], str, dict[str, Any]]] = [
    (
        ("user-prompt-correction.js", "CORRECTION_PY"),
        {"NB_CWD": "Z:/proj/app", "NB_QUERY": "actually that is wrong"},
        "memory_search",
        {"query": "actually that is wrong", "project_dir": "Z:/proj/app", "top_k": 3, "token_budget": 600},
    ),
    (
        ("memory-context-inject.js", "SEARCH_PY"),
        {"NB_CWD": "Z:/proj/app", "NB_QUERY": "docker container lifecycle", "NB_KEY": "bash:docker"},
        "memory_search",
        {"query": "docker container lifecycle", "project_dir": "Z:/proj/app", "top_k": 2, "token_budget": 400},
    ),
]
LOOKUP_IDS: list[str] = [row[0][0] for row in LOOKUPS]


@pytest.mark.parametrize(("hook", "env", "tool", "arguments"), LOOKUPS, ids=LOOKUP_IDS)
def test_a_lookup_asks_the_running_server(
    hook: tuple[str, str], env: dict[str, str], tool: str, arguments: dict[str, Any],
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    out: str = _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})

    assert server.calls == [{"name": tool, "arguments": arguments}]
    assert in_process.calls == []  # the model-loading path was not taken
    assert "FOUNDROW" in _context(out)


@pytest.mark.parametrize(("hook", "env", "tool", "arguments"), LOOKUPS, ids=LOOKUP_IDS)
def test_a_lookup_prints_the_same_by_either_path(
    hook: tuple[str, str], env: dict[str, str], tool: str, arguments: dict[str, Any],
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    through_server: str = _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})
    in_this_process: str = _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": "disabled-in-tests"})

    assert through_server == in_this_process != ""
    assert in_process.calls == [(tool, arguments)]


@pytest.mark.parametrize("score", [1e12, 10**15, float("inf")], ids=["large-float", "large-integer", "infinity"])
@pytest.mark.parametrize(("hook", "env", "tool", "arguments"), LOOKUPS, ids=LOOKUP_IDS)
def test_any_score_a_hook_can_print_is_taken_from_the_server(
    score: float, hook: tuple[str, str], env: dict[str, str], tool: str, arguments: dict[str, Any],
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """Scoring weights have no upper limit, so neither has a score. Only one that cannot be formatted is turned away."""
    server.results[tool] = {"results": [ROW | {"score": score}]}

    out: str = _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})

    assert in_process.calls == []  # a second lookup would also count the rows as read twice
    assert "FOUNDROW" in _context(out)


@pytest.mark.parametrize(("hook", "env", "tool", "arguments"), LOOKUPS, ids=LOOKUP_IDS)
@pytest.mark.parametrize("mode", ["http-500", "garbage", "tool-error", "null", "empty", "list"])
def test_an_answer_that_is_not_a_result_falls_back_to_the_in_process_tool(
    mode: str, hook: tuple[str, str], env: dict[str, str], tool: str, arguments: dict[str, Any],
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """A hook must not go silent, or report nothing found, because the server answered badly."""
    server.mode = mode

    out: str = _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})

    assert len(server.calls) == 1
    assert in_process.calls == [(tool, arguments)]
    assert "FOUNDROW" in _context(out)


@pytest.mark.parametrize("answer", [
    {"results": [None]},
    {"results": ["a row"]},
    {"results": [{"content": 5}]},
    {"results": [{"content": "ok", "tags": "not-a-list"}]},
    {"results": [{"content": "ok", "score": "high"}]},
    {"results": "none"},
    {"results": [{"content": "ok", "score": None}]},
    {"results": [{"content": "ok", "score": 0.9, "lexical_score": None}]},
    {"results": [{"content": "ok", "score": 0.9, "semantic_score": None}]},
    {"results": [{"content": "ok", "score": 0.9, "tags": [{}]}]},
    {"results": [{"content": "ok", "score": 10**400}]},
], ids=["null-row", "text-row", "content-not-text", "tags-not-a-list", "score-not-a-number", "results-not-a-list",
        "score-null", "lexical-score-null", "semantic-score-null", "tag-not-text", "score-too-large-to-print"])
@pytest.mark.parametrize(("hook", "env", "tool", "arguments"), LOOKUPS, ids=LOOKUP_IDS)
def test_rows_that_are_not_memory_rows_fall_back_to_the_in_process_tool(
    answer: dict[str, Any], hook: tuple[str, str], env: dict[str, str], tool: str, arguments: dict[str, Any],
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """Anything a hook would trip over while printing must be turned away before it gets there."""
    server.results[tool] = answer

    out: str = _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})

    assert in_process.calls == [(tool, arguments)]
    assert "FOUNDROW" in _context(out)


def test_a_server_that_is_not_there_falls_back_to_the_in_process_tool(
    in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    hook, env, tool, arguments = LOOKUPS[0]

    out: str = _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": f"http://127.0.0.1:{_closed_port()}/mcp"})

    assert in_process.calls == [(tool, arguments)]
    assert "FOUNDROW" in _context(out)


def test_the_server_answering_as_plain_json_is_understood(
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    hook, env, _, _ = LOOKUPS[0]
    server.mode = "json"

    out: str = _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})

    assert in_process.calls == []
    assert "FOUNDROW" in _context(out)


@pytest.mark.parametrize("address", [ELSEWHERE, "http://memory.example.com/mcp", "https://127.0.0.1:8787/mcp", "not a url"])
def test_only_a_loopback_address_is_ever_asked(
    address: str, in_process: InProcessTools, contacted: list[str], monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """Memory text must not leave the machine through a hook, whatever the variable says."""
    hook, env, tool, arguments = LOOKUPS[0]

    _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": address})

    assert contacted == []
    assert in_process.calls == [(tool, arguments)]


def test_a_redirect_to_another_machine_is_not_followed(
    server: StubMemoryServer, in_process: InProcessTools, contacted: list[str], monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """Checking the first address is not enough: the answer may point somewhere else."""
    hook, env, tool, arguments = LOOKUPS[0]
    server.mode = "redirect"

    out: str = _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})

    assert contacted == ["127.0.0.1"]
    assert len(server.calls) == 1
    assert in_process.calls == [(tool, arguments)]
    assert "FOUNDROW" in _context(out)


@pytest.mark.parametrize("mode", ["drip", "drip-headers", "drip-chunks"])
def test_an_answer_that_never_finishes_is_given_up_on(
    mode: str, server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """The time allowed is for the whole exchange. A slow trickle must not hold a hook for as
    long as it lasts, whether it is in the headers, the body or the framing of the body."""
    hook, env, tool, arguments = LOOKUPS[0]
    server.mode = mode
    server.drip_seconds = 3.0

    started: float = time.monotonic()
    out: str = _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url, "J5_SERVER_TIMEOUT": "0.5"})

    assert time.monotonic() - started < 2.0
    assert in_process.calls == [(tool, arguments)]
    assert "FOUNDROW" in _context(out)


def test_the_request_is_a_single_tools_call_post(
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    hook, env, _, _ = LOOKUPS[0]

    _run(hook_python(*hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})

    [request] = server.requests
    assert request["path"] == "/mcp"
    assert request["message"]["jsonrpc"] == "2.0"
    assert request["message"]["method"] == "tools/call"
    # The endpoint refuses a request that does not accept both of its answer forms.
    assert {"application/json", "text/event-stream"} <= {part.strip() for part in request["headers"]["Accept"].split(",")}


# ---------------------------------------------------------------------------
# PreCompact: one lookup, then one write when the model saved nothing. A write
# is different from a lookup: once the server has been asked, nobody knows
# whether it acted, so the write is not blindly made a second time.
# ---------------------------------------------------------------------------

PRECOMPACT_ENV: dict[str, str] = {
    "NB_CWD": "Z:/proj/app", "NB_SESSION_CWD": "Z:/wt/app-topic", "NB_BRANCH": "topic", "NB_RECENT": " M a.py|",
}
WROTE: str = "wrote a mechanical session-state floor"


def test_precompact_looks_up_and_writes_its_floor_through_the_server(
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    monkeypatch.delenv("NB_SID", raising=False)
    server.results["memory_recall"] = {"results": []}

    out: str = _run(hook_python("precompact-enforce.sh"), monkeypatch, capsys, PRECOMPACT_ENV | {"J5_SERVER_URL": server.url})

    assert [call["name"] for call in server.calls] == ["memory_recall", "memory_store"]
    assert server.calls[0]["arguments"] == {"project_dir": "Z:/proj/app", "initial_context": "session-state precompact", "top_k": 10}
    stored: dict[str, Any] = server.calls[1]["arguments"]
    assert stored["tags"] == ["session-state", "precompact", "mechanical-floor"]
    assert stored["project_dir"] == "Z:/proj/app"
    assert json.loads(stored["content"])["branch"] == "topic"
    # No session id: the argument is left out, because the server's schema takes a string or nothing.
    assert "source_session" not in stored
    assert in_process.calls == []
    assert WROTE in _context(out)


def test_precompact_with_no_server_does_both_in_process(
    in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """Nothing was sent, so nothing can have been written: the write is made here, once."""
    monkeypatch.setenv("NB_SID", "s-68")
    in_process.results["memory_recall"] = {"results": []}

    out: str = _run(hook_python("precompact-enforce.sh"), monkeypatch, capsys,
                    PRECOMPACT_ENV | {"J5_SERVER_URL": f"http://127.0.0.1:{_closed_port()}/mcp"})

    assert in_process.names() == ["memory_recall", "memory_store"]
    assert in_process.calls[1][1]["source_session"] == "s-68"
    assert WROTE in _context(out)


class StoredFloors:
    """The database the pre-compaction hook reads to see whether its floor was stored."""

    def __init__(self, mp: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.path: Path = tmp_path / "floors.db"
        self.reads: int = 0
        created: sqlite3.Connection = sqlite3.connect(str(self.path))
        created.executescript(_TEST_SCHEMA_SQL)
        created.close()
        mp.setenv("MEMORY_DB_PATH", str(self.path))
        config.get_settings.cache_clear()

        def _open(db_path: Path, embedding_dim: int = 384) -> sqlite3.Connection:
            # The real opener loads sqlite-vec; the hook only reads the plain memories table.
            assert Path(db_path) == self.path
            self.reads += 1
            conn: sqlite3.Connection = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            return conn

        mp.setattr(connection_module, "get_connection", _open)

    def store(self, arguments: dict[str, Any]) -> None:
        """What a server does with a `memory_store` call it was sent.

        Like the engine, a new checkpoint archives the project's earlier ones.
        """
        now: str = datetime.now(timezone.utc).isoformat()
        conn: sqlite3.Connection = sqlite3.connect(str(self.path))
        conn.execute("UPDATE memories SET tier = 'archived' WHERE project_dir = ?", (arguments["project_dir"],))
        conn.execute(
            "INSERT INTO memories (id, content, type, tags, created_at, updated_at, last_accessed, importance, project_dir)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"floor-{self.count() + 1}", arguments["content"], arguments["type"], json.dumps(arguments["tags"]),
             now, now, now, arguments["importance"], arguments["project_dir"]),
        )
        conn.commit()
        conn.close()

    def count(self) -> int:
        conn: sqlite3.Connection = sqlite3.connect(str(self.path))
        try:
            return conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        finally:
            conn.close()


@pytest.fixture()
def floors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    yield StoredFloors(monkeypatch, tmp_path)
    config.get_settings.cache_clear()


# A floor left by another session of the same project.
_ANOTHER_FLOOR: dict[str, Any] = {
    "content": json.dumps({"written_by": "precompact-enforce.sh", "written_at_utc": "2026-11-03T09:30:00+00:00"}),
    "type": "project", "tags": ["session-state", "precompact", "mechanical-floor"], "importance": 7.0,
    "project_dir": "Z:/proj/app",
}


def _server_stores_what_it_is_sent(server: StubMemoryServer, floors: StoredFloors) -> None:
    def on_call(name: Any, arguments: dict[str, Any]) -> None:
        if name == "memory_store":
            floors.store(arguments)

    server.on_call = on_call


@pytest.mark.parametrize("mode", ["garbage", "http-500", "null", "drip", "no-id"])
def test_precompact_does_not_write_twice_when_the_server_wrote_but_did_not_say_so(
    mode: str, server: StubMemoryServer, in_process: InProcessTools, floors: StoredFloors,
    monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    server.results["memory_recall"] = {"results": []}
    _server_stores_what_it_is_sent(server, floors)
    if mode == "no-id":
        server.results["memory_store"] = {"action": "inserted", "memory_id": None}
    else:
        server.modes["memory_store"] = mode
    server.drip_seconds = 2.0

    out: str = _run(hook_python("precompact-enforce.sh"), monkeypatch, capsys,
                    PRECOMPACT_ENV | {"J5_SERVER_URL": server.url, "J5_SERVER_TIMEOUT": "0.5"})

    assert [call["name"] for call in server.calls] == ["memory_recall", "memory_store"]
    # It read the database to see, loaded no model to do so, and did not write again.
    assert floors.reads == 1
    assert in_process.calls == []
    assert floors.count() == 1
    assert WROTE in _context(out)


def test_precompact_writes_in_process_when_the_server_did_not_write(
    server: StubMemoryServer, in_process: InProcessTools, floors: StoredFloors, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """The floor is what a session resumes from: an unconfirmed write must still end with one."""
    server.results["memory_recall"] = {"results": []}
    server.modes["memory_store"] = "http-500"

    out: str = _run(hook_python("precompact-enforce.sh"), monkeypatch, capsys, PRECOMPACT_ENV | {"J5_SERVER_URL": server.url})

    assert floors.reads == 1
    assert in_process.names() == ["memory_store"]
    assert WROTE in _context(out)


def test_precompact_does_not_take_another_floor_for_its_own(
    server: StubMemoryServer, in_process: InProcessTools, floors: StoredFloors, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """Another session of the same project can compact at the same moment and leave a floor too."""
    floors.store(_ANOTHER_FLOOR)
    server.results["memory_recall"] = {"results": []}
    server.modes["memory_store"] = "http-500"
    # A recall afterwards would return that other floor, stored a moment ago.
    in_process.results["memory_recall"] = {"results": [{
        "id": "other", "type": "project", "tags": _ANOTHER_FLOOR["tags"], "content": _ANOTHER_FLOOR["content"],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }]}

    out: str = _run(hook_python("precompact-enforce.sh"), monkeypatch, capsys, PRECOMPACT_ENV | {"J5_SERVER_URL": server.url})

    assert "memory_store" in in_process.names()
    assert WROTE in _context(out)


def test_precompact_finds_its_floor_behind_a_newer_checkpoint(
    server: StubMemoryServer, in_process: InProcessTools, floors: StoredFloors, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """The server stored the floor, did not say so, and another session's checkpoint landed right after it."""
    def on_call(name: Any, arguments: dict[str, Any]) -> None:
        if name == "memory_store":
            floors.store(arguments)
            floors.store(_ANOTHER_FLOOR)  # newer, and it archives the one before it

    server.on_call = on_call
    server.results["memory_recall"] = {"results": []}
    server.modes["memory_store"] = "http-500"

    out: str = _run(hook_python("precompact-enforce.sh"), monkeypatch, capsys, PRECOMPACT_ENV | {"J5_SERVER_URL": server.url})

    assert "memory_store" not in in_process.names()  # the floor is there; it is not written again
    assert floors.count() == 2
    assert WROTE in _context(out)


def test_precompact_still_writes_when_it_cannot_look_for_the_floor(
    server: StubMemoryServer, in_process: InProcessTools, floors: StoredFloors,
    monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """Not knowing is not a reason to leave a session with nothing to resume from."""
    def locked(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(connection_module, "get_connection", locked)
    server.results["memory_recall"] = {"results": []}
    server.modes["memory_store"] = "http-500"
    in_process.errors["memory_recall"] = RuntimeError("lookup unavailable")  # nor by a recall

    out: str = _run(hook_python("precompact-enforce.sh"), monkeypatch, capsys, PRECOMPACT_ENV | {"J5_SERVER_URL": server.url})

    assert "memory_store" in in_process.names()
    assert WROTE in _context(out)


# ---------------------------------------------------------------------------
# The shared prelude on its own.
# ---------------------------------------------------------------------------


def _prelude(monkeypatch: pytest.MonkeyPatch, url: str) -> dict[str, Any]:
    monkeypatch.setenv("J5_SERVER_URL", url)
    scope: dict[str, Any] = {}
    exec(compile(server_tool_prelude(), "prelude", "exec"), scope)
    return scope


def test_the_prelude_drops_arguments_that_are_none_only_for_the_server(
    server: StubMemoryServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server validates arguments against the tool's schema, where a missing value is absent, not null."""
    scope = _prelude(monkeypatch, server.url)
    seen: list[dict[str, Any]] = []

    async def in_process_tool(**kwargs: Any) -> Any:
        seen.append(kwargs)
        return {"results": []}

    asyncio.run(scope["j5_tool"]("memory_search", {"query": "q", "project_dir": None}, in_process_tool))
    assert server.calls == [{"name": "memory_search", "arguments": {"query": "q"}}]

    server.mode = "http-500"
    asyncio.run(scope["j5_tool"]("memory_search", {"query": "q", "project_dir": None}, in_process_tool))
    assert seen == [{"query": "q", "project_dir": None}]


def test_an_unconfirmed_write_is_raised_not_repeated(server: StubMemoryServer, monkeypatch: pytest.MonkeyPatch) -> None:
    scope = _prelude(monkeypatch, server.url)
    server.mode = "garbage"
    written: list[dict[str, Any]] = []

    async def in_process_store(**kwargs: Any) -> Any:
        written.append(kwargs)
        return {"action": "inserted", "memory_id": "x"}

    with pytest.raises(Exception, match="did not confirm"):
        asyncio.run(scope["j5_tool"]("memory_store", {"content": "c", "type": "project"}, in_process_store, repeatable=False))
    assert written == []


def test_a_write_the_server_was_never_sent_is_made_in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    scope = _prelude(monkeypatch, f"http://127.0.0.1:{_closed_port()}/mcp")
    written: list[dict[str, Any]] = []

    async def in_process_store(**kwargs: Any) -> Any:
        written.append(kwargs)
        return {"action": "inserted", "memory_id": "x"}

    result = asyncio.run(scope["j5_tool"]("memory_store", {"content": "c", "type": "project"}, in_process_store, repeatable=False))
    assert result == {"action": "inserted", "memory_id": "x"}
    assert written == [{"content": "c", "type": "project"}]
