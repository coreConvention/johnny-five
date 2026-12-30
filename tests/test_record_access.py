"""A read that nobody chose to make is not a use of the memory (issue #61).

The hooks list memories at every session start and compaction. Each row they got
back was counted as an access, so it ranked higher the next time and was listed
again, and it never became old enough to decay. The lookup before a tool call did
the same to whatever its fixed query finds. ``record_access=False`` lets a
caller say that its read is not a use. The default still counts, so a search a
model makes is unchanged.

The hook Python is executed in-process here, as in test_hook_server_path.py.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from claude_memory import config
from claude_memory.config import MemorySettings
from claude_memory.db import connection as connection_module
from claude_memory.db.queries import MemoryRecord, insert_memory
from claude_memory.mcp import tools
from claude_memory.server import list_tools

from tests.conftest import _TEST_SCHEMA_SQL, MockEncoder, load_vector_functions
from tests.hook_python import StubMemoryServer, hook_python

PROJECT: str = "/projects/example"
STORED: str = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()


# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------


@pytest.fixture()
def database(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[], sqlite3.Connection]:
    """A file database with three memories, which the tools open themselves."""
    path: Path = tmp_path / "memory.db"

    def connect(*_: Any, **__: Any) -> sqlite3.Connection:
        conn = sqlite3.connect(path)
        load_vector_functions(conn)
        conn.row_factory = sqlite3.Row
        return conn

    conn = connect()
    conn.executescript(_TEST_SCHEMA_SQL)
    encoder = MockEncoder()
    for number in range(3):
        content: str = f"deploy checklist number {number}"
        insert_memory(
            conn,
            MemoryRecord(
                id=f"m{number}", content=content, summary=None, type="lesson", tags=[],
                created_at=STORED, updated_at=STORED, last_accessed=STORED,
                access_count=number, importance=8.0, tier="hot", project_dir=PROJECT,
                source_session=None, supersedes=None, consolidated_from=[], metadata={},
            ),
            encoder.encode(content),
        )
    conn.commit()
    conn.close()

    # Vector search needs the sqlite-vec extension, which these tests replace.
    monkeypatch.setattr("claude_memory.retrieval.search.search_vec", lambda *a, **k: [])
    monkeypatch.setattr(tools, "_get_deps", lambda: (connect(), encoder, MemorySettings()))
    return connect


def _uses(connect: Callable[[], sqlite3.Connection]) -> dict[str, tuple[int, str]]:
    conn = connect()
    try:
        return {
            row["id"]: (row["access_count"], row["last_accessed"])
            for row in conn.execute("SELECT id, access_count, last_accessed FROM memories")
        }
    finally:
        conn.close()


READS: list[tuple[str, dict[str, Any]]] = [
    ("tool_memory_search", {"query": "deploy checklist", "project_dir": PROJECT}),
    ("tool_memory_recall", {"initial_context": "deploy checklist", "project_dir": PROJECT}),
]
READ_IDS: list[str] = [name for name, _ in READS]


@pytest.mark.parametrize(("tool", "arguments"), READS, ids=READ_IDS)
async def test_a_read_marked_as_not_a_use_moves_no_row(
    tool: str, arguments: dict[str, Any], database: Callable[[], sqlite3.Connection],
) -> None:
    before = _uses(database)
    result = await getattr(tools, tool)(**arguments, record_access=False)
    assert len(result["results"]) == 3
    assert _uses(database) == before


@pytest.mark.parametrize(("tool", "arguments"), READS, ids=READ_IDS)
async def test_a_read_counts_unless_told_otherwise(
    tool: str, arguments: dict[str, Any], database: Callable[[], sqlite3.Connection],
) -> None:
    before = _uses(database)
    await getattr(tools, tool)(**arguments)
    after = _uses(database)
    for id, (count, last_accessed) in before.items():
        assert after[id][0] == count + 1
        assert after[id][1] > last_accessed


@pytest.mark.parametrize("name", ["memory_search", "memory_recall"])
async def test_the_tool_schema_offers_the_parameter(name: str) -> None:
    schema = {tool.name: tool.inputSchema for tool in await list_tools()}[name]
    assert schema["properties"]["record_access"]["type"] == "boolean"
    assert schema["properties"]["record_access"]["default"] is True
    assert "record_access" not in schema["required"]


# ---------------------------------------------------------------------------
# The hooks
# ---------------------------------------------------------------------------

ROW: dict[str, Any] = {
    "id": "m1", "type": "lesson", "tags": [], "content": "FOUNDROW", "importance": 7.0,
    "score": 0.9, "semantic_score": 0.8, "lexical_score": 0.5,
    "created_at": STORED, "updated_at": STORED,
}
STORED_FLOOR: dict[str, Any] = {"action": "inserted", "memory_id": "new"}
# The hooks that read memories nobody asked for, and the tool each one reads with.
LISTING_HOOKS: list[str] = ["session-start-recall.sh", "precompact-enforce.sh", "memory-context-inject.js"]
LOOKUP_TOOLS: tuple[str, str] = ("memory_recall", "memory_search")


class Recorder:
    """The tools the hooks call, as a server that does or does not know the parameter has them."""

    def __init__(self, mp: pytest.MonkeyPatch, *, knows_parameter: bool) -> None:
        self.reads: list[dict[str, Any]] = []

        async def current(
            project_dir: str | None = None, initial_context: str = "", top_k: int | None = None,
            token_budget: int | None = None, record_access: bool = True,
        ) -> dict[str, Any]:
            self.reads.append({"record_access": record_access})
            return {"results": [ROW]}

        # The signature before issue #61: another keyword is a TypeError.
        async def older(
            project_dir: str | None = None, initial_context: str = "", top_k: int | None = None,
            token_budget: int | None = None,
        ) -> dict[str, Any]:
            self.reads.append({})
            return {"results": [ROW]}

        async def current_search(
            query: str, project_dir: str | None = None, top_k: int | None = None,
            token_budget: int | None = None, record_access: bool = True,
        ) -> dict[str, Any]:
            return await current(record_access=record_access)

        async def older_search(
            query: str, project_dir: str | None = None, top_k: int | None = None,
            token_budget: int | None = None,
        ) -> dict[str, Any]:
            return await older()

        async def store(**_: Any) -> dict[str, Any]:
            return STORED_FLOOR

        mp.setattr(tools, "tool_memory_recall", current if knows_parameter else older)
        mp.setattr(tools, "tool_memory_search", current_search if knows_parameter else older_search)
        mp.setattr(tools, "tool_memory_store", store)


@pytest.fixture()
def run_hook(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any) -> Callable[..., str]:
    """Run a hook's container Python against an empty database; returns what it printed."""
    path: Path = tmp_path / "hook.db"

    def connect(*_: Any, **__: Any) -> sqlite3.Connection:
        conn = sqlite3.connect(path)
        load_vector_functions(conn)
        conn.row_factory = sqlite3.Row
        return conn

    conn = connect()
    conn.executescript(_TEST_SCHEMA_SQL)
    conn.close()
    monkeypatch.setattr(connection_module, "get_connection", connect)
    monkeypatch.setattr(config, "get_settings", lambda: MemorySettings(db_path=path))

    def run(hook: str, server_url: str | None = None, marker: str | None = None) -> str:
        monkeypatch.setenv("NB_CWD", PROJECT)
        monkeypatch.setenv("NB_QUERY", "deploy checklist")
        marker = marker or ("SEARCH_PY" if hook.endswith(".js") else "PYEOF")
        if server_url is not None:
            monkeypatch.setenv("J5_SERVER_URL", server_url)
        capsys.readouterr()
        exec(compile(hook_python(hook, marker), "hook-python", "exec"), {"__name__": "__main__"})
        return capsys.readouterr().out

    return run


def _succeeded(hook: str, out: str) -> bool:
    """Whether the hook got its rows: each one says so in its own way."""
    context: str = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    return ("wrote a mechanical" if hook.startswith("precompact") else "FOUNDROW") in context


def _served() -> dict[str, Any]:
    return {**{tool: {"results": [ROW]} for tool in LOOKUP_TOOLS}, "memory_store": STORED_FLOOR}


def _reads(server: StubMemoryServer) -> list[dict[str, Any]]:
    return [call["arguments"] for call in server.calls if call["name"] in LOOKUP_TOOLS]


@pytest.mark.parametrize("hook", LISTING_HOOKS)
def test_a_listing_hook_tells_the_running_server_its_read_is_not_a_use(
    hook: str, run_hook: Callable[..., str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = Recorder(monkeypatch, knows_parameter=True)
    with StubMemoryServer() as server:
        server.results = _served()
        out = run_hook(hook, server.url)
    assert [arguments.get("record_access") for arguments in _reads(server)] == [False]
    assert recorder.reads == []
    assert _succeeded(hook, out)


@pytest.mark.parametrize("hook", LISTING_HOOKS)
def test_a_listing_hook_says_the_same_when_it_calls_the_tool_itself(
    hook: str, run_hook: Callable[..., str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = Recorder(monkeypatch, knows_parameter=True)
    out = run_hook(hook)
    assert recorder.reads == [{"record_access": False}]
    assert _succeeded(hook, out)


@pytest.mark.parametrize("hook", LISTING_HOOKS)
def test_a_listing_hook_works_with_a_server_that_predates_the_parameter(
    hook: str, run_hook: Callable[..., str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The container is rebuilt separately from the hooks, so the hook can be the newer one."""
    Recorder(monkeypatch, knows_parameter=False)
    with StubMemoryServer() as server:
        server.results = _served()
        out = run_hook(hook, server.url)
    reads = _reads(server)
    # Not sent, so the server answers at the first try: no failed call, no
    # second lookup in this process with a model to load.
    assert len(reads) == 1 and "record_access" not in reads[0]
    assert _succeeded(hook, out)


@pytest.mark.parametrize("hook", LISTING_HOOKS)
def test_a_listing_hook_calls_an_older_tool_itself_without_the_parameter(
    hook: str, run_hook: Callable[..., str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = Recorder(monkeypatch, knows_parameter=False)
    out = run_hook(hook)
    assert recorder.reads == [{}]
    assert _succeeded(hook, out)


@pytest.mark.parametrize("hook", LISTING_HOOKS)
def test_the_server_accepts_what_a_listing_hook_sends(
    hook: str, run_hook: Callable[..., str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP library refuses a call that its tool's schema does not allow.

    The hook then calls the tool itself, so it still prints its rows, but it
    first has to load the model, every time. The stub server takes
    anything, so only this check sees it.
    """
    Recorder(monkeypatch, knows_parameter=True)
    schemas = {tool.name: tool.inputSchema for tool in asyncio.run(list_tools())}
    with StubMemoryServer() as server:
        server.results = _served()
        run_hook(hook, server.url)
    assert server.calls
    for call in server.calls:
        jsonschema.validate(call["arguments"], schemas[call["name"]])


@pytest.mark.parametrize(("knows_parameter", "rows"), [(True, 160), (False, 40)], ids=["current", "older"])
def test_session_start_asks_an_older_server_for_fewer_rows(
    knows_parameter: bool, rows: int, run_hook: Callable[..., str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More rows fill the preferences section (issue #79), but an older server counts each as used."""
    Recorder(monkeypatch, knows_parameter=knows_parameter)
    with StubMemoryServer() as server:
        server.results = {"memory_recall": {"results": [ROW]}}
        run_hook("session-start-recall.sh", server.url)
    assert [call["arguments"]["top_k"] for call in server.calls] == [rows]


@pytest.mark.parametrize("marker", ["FIRST_MESSAGE_PY", "CORRECTION_PY"])
def test_a_lookup_for_the_users_own_words_still_counts(
    marker: str, run_hook: Callable[..., str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the user wrote chose these rows, so finding them is a use."""
    Recorder(monkeypatch, knows_parameter=True)
    with StubMemoryServer() as server:
        server.results = _served()
        out = run_hook("user-prompt-correction.js", server.url, marker)
    reads = _reads(server)
    assert len(reads) == 1 and reads[0].get("record_access", True) is True
    assert "FOUNDROW" in out
