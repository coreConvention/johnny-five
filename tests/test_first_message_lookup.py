"""First-message lookup renderer contract (issue #65).

The Python that ``setup/hooks/user-prompt-correction.sh`` pipes into the
container for a session's first message is executed in-process, with the
engine's search stubbed. The shell side (when the lookup runs, and with what
query) is covered end to end in ``test_hook_contracts.py``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from claude_memory.db import queries
from claude_memory.mcp import tools

from tests.hook_python import StubMemoryServer, hook_python

HOOK: Path = Path(__file__).parents[1] / "setup" / "hooks" / "user-prompt-correction.sh"
HEADER: str = "# Memories matching this session's first message"
CHECKPOINT_TAGS: tuple[str, ...] = ("session-state", "kind:session-state", "precompact")


def _lookup_source() -> str:
    return hook_python(HOOK.name, marker="FIRSTPY")


def _row(id: str, type: str, content: str, *, tags: list[str] | None = None,
         similarity: float | None = 0.8, created_at: str = "2026-11-03T09:30:00+00:00") -> dict[str, Any]:
    row: dict[str, Any] = {"id": id, "type": type, "tags": tags or [], "content": content,
                           "created_at": created_at}
    if similarity is not None:
        row["semantic_score"] = similarity
    return row


def _query_helper_command() -> list[str]:
    """The host-side Python call that turns the payload into the query, as the hook spells it."""
    source: str = HOOK.read_text(encoding="utf-8")
    marker: str = "FM_QUERY=\"$(printf '%s' \"$J5_PAYLOAD\" | python "
    begin: int = source.index(marker) + len(marker)
    code_begin: int = source.index("-c '", begin) + len("-c '")
    code: str = source[code_begin : source.index("' 2>/dev/null)\"", code_begin)]
    return [sys.executable, *source[begin : code_begin - len("-c '")].split(), "-c", code]


def test_the_query_helper_does_not_import_modules_from_the_project_folder(tmp_path: Path) -> None:
    """Hooks run inside the project. A file there named like a standard module must not run."""
    (tmp_path / "json.py").write_text(
        "open(__file__ + '.ran', 'w').close()\nraise ImportError('planted module')\n", encoding="utf-8"
    )
    result = subprocess.run(
        _query_helper_command(),
        input=json.dumps({"prompt": "Port the importer"}).encode("utf-8"),
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert not (tmp_path / "json.py.ran").exists()
    assert result.stdout.decode("utf-8") == "Port the importer"


class Lookup:
    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.mp = mp
        self.rows: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.error: Exception | None = None

        async def _search(**kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            if self.error is not None:
                raise self.error
            return {"results": self.rows[: kwargs["top_k"]]}

        mp.setattr(tools, "tool_memory_search", _search)

    def run(self, capsys: Any, query: str = "port the importer", cwd: str = "Z:/proj/app") -> str:
        """The additionalContext the lookup prints, or '' when it prints nothing."""
        self.mp.setenv("NB_QUERY", query)
        self.mp.setenv("NB_CWD", cwd)
        capsys.readouterr()
        exec(compile(_lookup_source(), "first-message-lookup", "exec"), {"__name__": "__main__"})
        out: str = capsys.readouterr().out
        if not out:
            return ""
        payload: dict[str, Any] = json.loads(out)
        assert payload["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
        return payload["hookSpecificOutput"]["additionalContext"]


@pytest.fixture()
def lookup(monkeypatch: pytest.MonkeyPatch) -> Lookup:
    return Lookup(monkeypatch)


def test_rows_are_printed_in_the_order_given_with_type_and_day(lookup: Lookup, capsys) -> None:
    lookup.rows = [_row("a", "lesson", "FIRSTROW\nsecond line", created_at="2026-12-20T08:00:00+00:00"),
                   _row("b", "project", "SECONDROW", created_at="2026-09-01T00:00:00+00:00")]
    text: str = lookup.run(capsys)
    assert text.startswith(f"{HEADER}\n- [lesson, 2026-12-20] FIRSTROW second line\n- [project, 2026-09-01] SECONDROW\n")


def test_the_search_is_scoped_to_the_project_and_uses_the_message(lookup: Lookup, capsys) -> None:
    lookup.rows = [_row("a", "lesson", "ROW")]
    lookup.run(capsys, query="port the importer", cwd="Z:/proj/app")
    assert lookup.calls[0]["query"] == "port the importer"
    assert lookup.calls[0]["project_dir"] == "Z:/proj/app"


def test_the_lookup_asks_the_running_server(lookup: Lookup, capsys) -> None:
    with StubMemoryServer() as server:
        server.results["memory_search"] = {"results": [_row("s", "lesson", "FROMSERVER")]}
        lookup.mp.setenv("J5_SERVER_URL", server.url)
        text: str = lookup.run(capsys, query="port the importer", cwd="Z:/proj/app")

    assert server.calls == [{"name": "memory_search", "arguments": {"query": "port the importer", "project_dir": "Z:/proj/app", "top_k": 10}}]
    assert lookup.calls == []  # the model-loading path was not taken
    assert "FROMSERVER" in text


def test_the_lookup_prints_the_same_by_either_path(lookup: Lookup, capsys) -> None:
    lookup.rows = [_row("c", "project", "OLDCHECKPOINT", tags=["session-state"]), _row("a", "lesson", "ROWA"),
                   _row("w", "lesson", "LOOSEMATCH", similarity=0.1), _row("b", "project", "ROWB")]
    in_this_process: str = lookup.run(capsys)
    with StubMemoryServer() as server:
        server.results["memory_search"] = {"results": lookup.rows}
        lookup.mp.setenv("J5_SERVER_URL", server.url)
        through_server: str = lookup.run(capsys)

    assert through_server == in_this_process
    assert "ROWA" in through_server


def test_the_lookup_falls_back_when_the_server_fails(lookup: Lookup, capsys) -> None:
    lookup.rows = [_row("a", "lesson", "INPROCESSROW")]
    with StubMemoryServer() as server:
        server.mode = "http-500"
        lookup.mp.setenv("J5_SERVER_URL", server.url)
        text: str = lookup.run(capsys)

    assert len(lookup.calls) == 1
    assert "INPROCESSROW" in text


@pytest.mark.parametrize("tag", CHECKPOINT_TAGS)
def test_checkpoint_rows_are_not_printed(lookup: Lookup, capsys, tag: str) -> None:
    lookup.rows = [_row("c", "project", "OLDCHECKPOINT", tags=["area:x", tag]),
                   _row("p", "project", "PLAINPROJECT", tags=["area:x"])]
    text: str = lookup.run(capsys)
    assert "OLDCHECKPOINT" not in text
    assert "PLAINPROJECT" in text


@pytest.mark.parametrize("tag", CHECKPOINT_TAGS)
@pytest.mark.parametrize("row_type", ["lesson", "user", "feedback"])
def test_a_checkpoint_tag_never_hides_a_lesson_or_a_preference(
    lookup: Lookup, capsys, tag: str, row_type: str
) -> None:
    lookup.rows = [_row("d", row_type, "DURABLEROW", tags=[tag])]
    assert "DURABLEROW" in lookup.run(capsys)


def test_the_engine_marks_a_session_state_with_the_same_tags() -> None:
    """The hook spells the tags out, so a tag added to the engine's set must be added here and there."""
    assert set(queries.SESSION_STATE_TAGS) == set(CHECKPOINT_TAGS)


def test_loosely_related_rows_are_dropped(lookup: Lookup, capsys) -> None:
    lookup.rows = [_row("a", "lesson", "CLOSEMATCH", similarity=0.40),
                   _row("b", "lesson", "LOOSEMATCH", similarity=0.39)]
    text: str = lookup.run(capsys)
    assert "CLOSEMATCH" in text
    assert "LOOSEMATCH" not in text


def test_a_row_without_a_similarity_is_kept(lookup: Lookup, capsys) -> None:
    """An older server does not report the score; it must not silence the lookup."""
    lookup.rows = [_row("a", "lesson", "UNSCOREDROW", similarity=None)]
    assert "UNSCOREDROW" in lookup.run(capsys)


def test_at_most_five_rows_are_printed_and_skipped_rows_do_not_count(lookup: Lookup, capsys) -> None:
    lookup.rows = ([_row("c", "project", "OLDCHECKPOINT", tags=["session-state"]),
                    _row("w", "lesson", "LOOSEMATCH", similarity=0.1)]
                   + [_row(f"r{i}", "lesson", f"ROW{i}") for i in range(7)])
    text: str = lookup.run(capsys)
    assert [line[-4:] for line in text.split("\n") if line.startswith("- ")] == ["ROW0", "ROW1", "ROW2", "ROW3", "ROW4"]


@pytest.mark.parametrize("rows", [
    [],
    [_row("c", "project", "OLDCHECKPOINT", tags=["precompact"])],
    [_row("w", "lesson", "LOOSEMATCH", similarity=0.2)],
], ids=["no-results", "only-checkpoints", "only-loose-matches"])
def test_nothing_worth_showing_prints_nothing(lookup: Lookup, capsys, rows: list[dict[str, Any]]) -> None:
    lookup.rows = rows
    assert lookup.run(capsys) == ""


def test_a_blank_query_is_not_searched(lookup: Lookup, capsys) -> None:
    assert lookup.run(capsys, query="  ") == ""
    assert lookup.calls == []


def test_a_failed_search_prints_nothing(lookup: Lookup, capsys) -> None:
    """The lookup is an extra: an error must not put a notice in front of the user's first message."""
    lookup.error = RuntimeError("disk on fire")
    assert lookup.run(capsys) == ""
