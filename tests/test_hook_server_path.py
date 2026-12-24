"""Hooks ask the memory server that is already running (issue #68).

Every hook lookup used to start a new Python process in the container that
loaded the embedding model before it could search. The hook Python now asks the
server over its Streamable HTTP endpoint on the loopback address, and calls the
tool in its own process, as before, only when that fails.

The Python each hook pipes to the container is executed in-process here, with a
stand-in for the server and with the in-process tools replaced by recorders.
"""

from __future__ import annotations

import json
import socket
from typing import Any

import pytest

from claude_memory.mcp import tools

from tests.hook_python import StubMemoryServer, hook_python, server_tool_prelude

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
        for name in self.results:
            mp.setattr(tools, f"tool_{name}", self._recorder(name))

    def _recorder(self, name: str):
        async def call(**kwargs: Any) -> Any:
            self.calls.append((name, kwargs))
            return self.results[name]
        return call


def _run(source: str, mp: pytest.MonkeyPatch, capsys: Any, env: dict[str, str]) -> str:
    for key, value in env.items():
        mp.setenv(key, value)
    capsys.readouterr()
    exec(compile(source, "hook-python", "exec"), {"__name__": "__main__"})
    return capsys.readouterr().out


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


# One row per hook block that looks memories up with a plain tool call. The
# session-start block also reads the database directly and is covered in
# test_session_start_render.py.
LOOKUPS: list[tuple[str, dict[str, str], str, dict[str, Any]]] = [
    (
        "user-prompt-correction.sh",
        {"NB_CWD": "Z:/proj/app", "NB_QUERY": "actually that is wrong"},
        "memory_search",
        {"query": "actually that is wrong", "project_dir": "Z:/proj/app", "top_k": 3, "token_budget": 600},
    ),
    (
        "memory-context-inject.sh",
        {"NB_CWD": "Z:/proj/app", "NB_QUERY": "docker container lifecycle", "NB_KEY": "bash:docker"},
        "memory_search",
        {"query": "docker container lifecycle", "project_dir": "Z:/proj/app", "top_k": 2, "token_budget": 400},
    ),
]


@pytest.mark.parametrize(("hook", "env", "tool", "arguments"), LOOKUPS, ids=[row[0] for row in LOOKUPS])
def test_a_lookup_asks_the_running_server(
    hook: str, env: dict[str, str], tool: str, arguments: dict[str, Any],
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    out: str = _run(hook_python(hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})

    assert server.calls == [{"name": tool, "arguments": arguments}]
    assert in_process.calls == []  # the model-loading path was not taken
    assert "FOUNDROW" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(("hook", "env", "tool", "arguments"), LOOKUPS, ids=[row[0] for row in LOOKUPS])
def test_a_lookup_prints_the_same_by_either_path(
    hook: str, env: dict[str, str], tool: str, arguments: dict[str, Any],
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    through_server: str = _run(hook_python(hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})
    in_this_process: str = _run(hook_python(hook), monkeypatch, capsys, env | {"J5_SERVER_URL": "disabled-in-tests"})

    assert through_server == in_this_process != ""
    assert in_process.calls == [(tool, arguments)]


@pytest.mark.parametrize("mode", ["http-500", "garbage", "tool-error"])
def test_a_server_that_fails_falls_back_to_the_in_process_tool(
    mode: str, server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """A hook must not go silent because the server call failed."""
    hook, env, tool, arguments = LOOKUPS[0]
    server.mode = mode

    out: str = _run(hook_python(hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})

    assert len(server.calls) == 1
    assert in_process.calls == [(tool, arguments)]
    assert "FOUNDROW" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_a_server_that_is_not_there_falls_back_to_the_in_process_tool(
    in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    hook, env, tool, arguments = LOOKUPS[0]
    with socket.socket() as probe:  # a loopback port nothing listens on
        probe.bind(("127.0.0.1", 0))
        closed_port: int = probe.getsockname()[1]

    out: str = _run(hook_python(hook), monkeypatch, capsys, env | {"J5_SERVER_URL": f"http://127.0.0.1:{closed_port}/mcp"})

    assert in_process.calls == [(tool, arguments)]
    assert "FOUNDROW" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_the_server_answering_as_plain_json_is_understood(
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    hook, env, _, _ = LOOKUPS[0]
    server.mode = "json"

    out: str = _run(hook_python(hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})

    assert in_process.calls == []
    assert "FOUNDROW" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("address", ["http://192.0.2.7:8787/mcp", "http://memory.example.com/mcp", "not a url"])
def test_only_a_loopback_address_is_ever_asked(
    address: str, server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    """Memory text must not leave the machine through a hook, whatever the variable says."""
    hook, env, tool, arguments = LOOKUPS[0]
    opened: list[Any] = []
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: opened.append(a) or (_ for _ in ()).throw(OSError("blocked")))

    _run(hook_python(hook), monkeypatch, capsys, env | {"J5_SERVER_URL": address})

    assert opened == []
    assert in_process.calls == [(tool, arguments)]


def test_the_request_is_a_single_tools_call_post(
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    hook, env, _, _ = LOOKUPS[0]

    _run(hook_python(hook), monkeypatch, capsys, env | {"J5_SERVER_URL": server.url})

    [request] = server.requests
    assert request["path"] == "/mcp"
    assert request["message"]["jsonrpc"] == "2.0"
    assert request["message"]["method"] == "tools/call"
    # The endpoint refuses a request that does not accept both of its answer forms.
    assert {"application/json", "text/event-stream"} <= {part.strip() for part in request["headers"]["Accept"].split(",")}


# ---------------------------------------------------------------------------
# PreCompact: one lookup, then one write when the model saved nothing.
# ---------------------------------------------------------------------------

PRECOMPACT_ENV: dict[str, str] = {
    "NB_CWD": "Z:/proj/app", "NB_SESSION_CWD": "Z:/wt/app-topic", "NB_BRANCH": "topic", "NB_RECENT": " M a.py|",
}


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
    assert "wrote a mechanical session-state floor" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_precompact_falls_back_for_the_lookup_and_the_write(
    server: StubMemoryServer, in_process: InProcessTools, monkeypatch: pytest.MonkeyPatch, capsys: Any,
) -> None:
    monkeypatch.setenv("NB_SID", "s-68")
    server.mode = "http-500"
    in_process.results["memory_recall"] = {"results": []}

    out: str = _run(hook_python("precompact-enforce.sh"), monkeypatch, capsys, PRECOMPACT_ENV | {"J5_SERVER_URL": server.url})

    assert [name for name, _ in in_process.calls] == ["memory_recall", "memory_store"]
    assert in_process.calls[1][1]["source_session"] == "s-68"
    assert "wrote a mechanical session-state floor" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


# ---------------------------------------------------------------------------
# The shared prelude on its own.
# ---------------------------------------------------------------------------


def test_the_prelude_drops_arguments_that_are_none_only_for_the_server(
    server: StubMemoryServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server validates arguments against the tool's schema, where a missing value is absent, not null."""
    import asyncio

    monkeypatch.setenv("J5_SERVER_URL", server.url)
    scope: dict[str, Any] = {}
    exec(compile(server_tool_prelude(), "prelude", "exec"), scope)
    seen: list[dict[str, Any]] = []

    async def in_process_tool(**kwargs: Any) -> Any:
        seen.append(kwargs)
        return {"results": []}

    asyncio.run(scope["j5_tool"]("memory_search", {"query": "q", "project_dir": None}, in_process_tool))
    assert server.calls == [{"name": "memory_search", "arguments": {"query": "q"}}]

    server.mode = "http-500"
    asyncio.run(scope["j5_tool"]("memory_search", {"query": "q", "project_dir": None}, in_process_tool))
    assert seen == [{"query": "q", "project_dir": None}]
