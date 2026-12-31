"""A memory or a search text has a maximum length (issue #94).

Encoding runs in the server's event loop, so one very long text would hold up
every session. It is refused before anything is encoded, through both entry
points, and the answer does not repeat the text.
"""

from __future__ import annotations

import json

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams
from fastapi.testclient import TestClient

from claude_memory.api.app import create_app
from claude_memory.mcp import tools
from claude_memory.server import app

MAX_TEXT_CHARS = 100_000
TOO_LONG: str = "x" * (MAX_TEXT_CHARS + 1)

MCP_CALLS: list[tuple[str, dict]] = [
    ("memory_store", {"content": TOO_LONG, "type": "lesson"}),
    ("memory_update", {"memory_id": "m", "content": TOO_LONG}),
    ("memory_search", {"query": TOO_LONG}),
    ("memory_recall", {"initial_context": TOO_LONG}),
]
HTTP_CALLS: list[tuple[str, str, dict]] = [
    ("POST", "/api/v1/memories", {"content": TOO_LONG, "type": "lesson"}),
    ("PATCH", "/api/v1/memories/m", {"content": TOO_LONG}),
    ("POST", "/api/v1/memories/search", {"query": TOO_LONG}),
    ("POST", "/api/v1/memories/recall", {"initial_context": TOO_LONG}),
]


class Reached(Exception):
    """The tool went on to open the database and load the model."""


@pytest.fixture(autouse=True)
def _nothing_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    def reached() -> None:
        raise Reached("went past the length check")

    monkeypatch.setattr(tools, "_get_deps", reached)


@pytest.mark.parametrize(("name", "arguments"), MCP_CALLS, ids=[name for name, _ in MCP_CALLS])
async def test_an_mcp_call_with_a_text_over_the_limit_is_refused(name: str, arguments: dict) -> None:
    # Through the registered handler, because that is what sets the error flag.
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
    result = (await app.request_handlers[CallToolRequest](request)).root

    assert result.isError is True, "a refused text must not look stored"
    [answer] = result.content
    error: str = json.loads(answer.text)["error"]
    assert "100,001 characters" in error and "at most 100,000" in error
    assert len(answer.text) < 500, "the answer repeats the text"


@pytest.mark.parametrize(("method", "path", "body"), HTTP_CALLS, ids=[f"{m} {p}" for m, p, _ in HTTP_CALLS])
def test_an_http_call_with_a_text_over_the_limit_is_refused(method: str, path: str, body: dict) -> None:
    answer = TestClient(create_app()).request(method, path, json=body)

    assert answer.status_code == 413
    assert "at most 100,000" in answer.json()["detail"]
    assert len(answer.text) < 500, "the answer repeats the text"


async def test_a_text_at_the_limit_is_accepted() -> None:
    at_limit: str = "x" * MAX_TEXT_CHARS
    for call in (
        tools.tool_memory_store(content=at_limit, type="lesson"),
        tools.tool_memory_update("m", content=at_limit),
        tools.tool_memory_search(query=at_limit),
        tools.tool_memory_recall(initial_context=at_limit),
    ):
        with pytest.raises(Reached):
            await call
