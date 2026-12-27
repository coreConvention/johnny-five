"""Helpers for running the Python that the shell hooks pipe into the container.

Not a test module. The hooks send ``python -`` a small shared prelude,
``setup/hooks/lib/j5-server-tool.py``, followed by their own block;
``hook_python`` rebuilds that text. ``StubMemoryServer`` stands in for the memory server's
Streamable HTTP endpoint and records each tool call it receives.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HOOKS_DIR: Path = Path(__file__).parents[1] / "setup" / "hooks"

# A documentation-only address (RFC 5737): nothing may ever be sent to it.
ELSEWHERE: str = "http://192.0.2.7:8787/mcp"


def heredoc(text: str, marker: str) -> str:
    """The body of the here-document that starts on the line containing ``<<'marker'``."""
    lines: list[str] = text.splitlines()
    start: int = next(i for i, ln in enumerate(lines) if f"<<'{marker}'" in ln)
    end: int = next(i for i in range(start + 1, len(lines)) if lines[i] == marker)
    return "\n".join(lines[start + 1 : end])


def server_tool_prelude() -> str:
    """The Python every hook block is prefixed with: how to ask the running server."""
    return (HOOKS_DIR / "lib" / "j5-server-tool.py").read_text(encoding="utf-8")


def hook_python(hook_name: str, marker: str = "PYEOF") -> str:
    """What ``python -`` receives from ``hook_name``: the prelude, then the hook's own block.

    ``marker`` names the block: a here-document in a shell hook, a constant in a Node one.
    """
    source: str = (HOOKS_DIR / hook_name).read_text(encoding="utf-8")
    if hook_name.endswith(".js"):
        found = re.search(rf"^const {marker} = String\.raw`\n(.*?)^`;$", source, re.DOTALL | re.MULTILINE)
        assert found is not None, f"{hook_name} has no {marker}"
        block: str = found.group(1)
    else:
        block = heredoc(source, marker)
    return server_tool_prelude() + "\n" + block


class StubMemoryServer:
    """A loopback HTTP server that answers ``tools/call`` the way the memory server does.

    ``mode`` chooses the answer, and ``modes`` overrides it for one tool:

    - ``event``: one server-sent event, as the real endpoint answers (the default)
    - ``json``: the same answer as plain JSON
    - ``http-500``, ``garbage``: a failed or unreadable answer
    - ``tool-error``: the server's own shape for a tool that raised
    - ``null``, ``empty``, ``list``: a well-formed answer that is not a result
    - ``redirect``: a redirect to an address that is not on this machine
    - ``drip``, ``drip-headers``, ``drip-chunks``: an answer that keeps arriving, a
      little at a time, for ``drip_seconds``: in its body, its header block, or
      the framing of a chunked body

    A result of any shape can be served by putting it in ``results``.
    ``on_call``, when set, is called with each tool name and its arguments
    before the answer goes out: what the server did with the call, whatever it
    then says about it.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []
        self.results: dict[str, Any] = {}
        self.mode: str = "event"
        self.modes: dict[str, str] = {}
        self.drip_seconds: float = 3.0
        self.on_call: Callable[[Any, dict[str, Any]], None] | None = None
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server's name
                body: bytes = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                message: dict[str, Any] = json.loads(body)
                stub.requests.append({"path": self.path, "headers": dict(self.headers), "message": message})
                params: dict[str, Any] = message.get("params") or {}
                name: Any = params.get("name")
                stub.calls.append({"name": name, "arguments": params.get("arguments")})
                if stub.on_call is not None:
                    stub.on_call(name, params.get("arguments") or {})
                mode: str = stub.modes.get(name, stub.mode)

                if mode == "http-500":
                    self.send_response(500)
                    self.end_headers()
                    return
                if mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", ELSEWHERE)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if mode in ("drip", "drip-headers", "drip-chunks"):
                    # Where the trickle is: in the body, in the header block,
                    # or in the framing of a chunked body.
                    if mode == "drip-headers":
                        start, piece = b"HTTP/1.1 200 OK\r\n", b"X-Still-Working: 1\r\n"
                    elif mode == "drip-chunks":
                        start = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
                        piece = b"1"  # one more digit of a chunk size that never ends
                    else:
                        start = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                        piece = b": still working\r\n"
                    stop: float = time.monotonic() + stub.drip_seconds
                    try:
                        self.wfile.write(start)
                        while time.monotonic() < stop:
                            self.wfile.write(piece)
                            self.wfile.flush()
                            time.sleep(0.1)
                    except OSError:
                        pass  # the client gave up, as it should
                    self.close_connection = True
                    return

                if mode == "garbage":
                    payload, content_type = b"not an answer", "text/plain"
                else:
                    value: Any = stub.results.get(name, {"results": []})
                    if mode == "tool-error":
                        value = {"error": "disk on fire", "tool": name}
                    elif mode in ("null", "empty", "list"):
                        value = {"null": None, "empty": {}, "list": []}[mode]
                    answer: str = json.dumps({
                        "jsonrpc": "2.0",
                        "id": message.get("id"),
                        "result": {"content": [{"type": "text", "text": json.dumps(value, indent=2)}], "isError": False},
                    })
                    if mode == "json":
                        payload, content_type = answer.encode("utf-8"), "application/json"
                    else:
                        payload, content_type = f"event: message\r\ndata: {answer}\r\n\r\n".encode("utf-8"), "text/event-stream"
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:  # keep test output clean
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/mcp"

    def __enter__(self) -> "StubMemoryServer":
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
