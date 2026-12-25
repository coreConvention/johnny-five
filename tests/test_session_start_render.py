"""SessionStart hook renderer contract (issues #28/#29/#60).

The Python embedded in ``setup/hooks/session-start-recall.sh`` is executed
in-process with recall stubbed and the resume lookup pointed at a seeded DB.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from claude_memory import config
from claude_memory.db import connection as connection_module
from claude_memory.db import queries
from claude_memory.lifecycle.dedup import store_with_dedup
from claude_memory.mcp import tools

from tests.conftest import _TEST_SCHEMA_SQL, MockEncoder, every_row_is_near
from tests.hook_python import StubMemoryServer, hook_python

HOOK: Path = Path(__file__).parents[1] / "setup" / "hooks" / "session-start-recall.sh"
CWD: str = "Z:/proj/app"
HDR: str = "## Last session-state"


def _hook_source() -> str:
    return hook_python(HOOK.name)


def _rr(id: str, type: str, content: str, tags: list[str] | None = None) -> dict[str, Any]:
    return {"id": id, "type": type, "tags": tags or [], "content": content,
            "importance": 6.0, "created_at": "2026-09-01T00:00:00+00:00"}


class _Tracked:
    """Delegating connection wrapper that records close()."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.closed: int = 0

    def close(self) -> None:
        self.closed += 1
        self._conn.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class Harness:
    def __init__(self, mp: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.mp = mp
        self.db: Path = tmp_path / "hook.db"
        self.calls: list[dict[str, Any]] = []
        self.opened: list[_Tracked] = []
        self.results: list[dict[str, Any]] = [_rr("x", "lesson", "l")]
        c = sqlite3.connect(str(self.db))
        c.executescript(_TEST_SCHEMA_SQL)
        c.close()
        mp.setenv("MEMORY_DB_PATH", str(self.db))
        mp.delenv("NB_SESSION_ROOT", raising=False)
        config.get_settings.cache_clear()

        def _open(db_path: Path, embedding_dim: int = 384) -> sqlite3.Connection:
            # Real opener needs sqlite-vec (stubbed in tests); lookup only
            # reads the plain memories table.
            assert Path(db_path) == self.db
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            tracked = _Tracked(conn)
            self.opened.append(tracked)
            return tracked  # type: ignore[return-value]

        async def _recall(**kwargs: Any) -> dict[str, Any]:
            # Like the real recall, never more rows than the hook asked for.
            self.calls.append(kwargs)
            return {"results": self.results[: kwargs["top_k"]]}

        mp.setattr(connection_module, "get_connection", _open)
        mp.setattr(tools, "tool_memory_recall", _recall)

    def seed(self, created_at: str, *, tags: list[str] | None = None,
             content: str = "resume body", id: str = "r1") -> None:
        c = sqlite3.connect(str(self.db))
        c.execute(
            "INSERT INTO memories (id, content, type, tags, created_at, updated_at,"
            " last_accessed, importance, project_dir) VALUES (?, ?, 'project', ?, ?, ?, ?, 7.5, ?)",
            (id, content, json.dumps(tags or ["session-state"]), created_at,
             created_at, created_at, CWD),
        )
        c.commit()
        c.close()

    def run(self, capsys: Any, cwd: str = CWD, root: str | None = None,
            branch_context: str | None = None) -> str:
        self.mp.setenv("NB_CWD", cwd)
        for name, value in (("NB_SESSION_ROOT", root), ("NB_BRANCH_CONTEXT", branch_context)):
            if value:
                self.mp.setenv(name, value)
            else:
                self.mp.delenv(name, raising=False)
        capsys.readouterr()
        exec(compile(_hook_source(), "session-start-recall", "exec"), {"__name__": "__main__"})
        return json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]


@pytest.fixture()
def hook(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    yield Harness(monkeypatch, tmp_path)
    config.get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Recall query (issue #60). Pre-change it was the fixed phrase 'session start
# resume context' plus the project folder name, which matched memories about
# sessions. It is now the first of: the opening of the newest session-state,
# the topic branch with its last commit subjects, the empty string.
# ---------------------------------------------------------------------------

BRANCH_CONTEXT: str = "fix/60-recall-query make the recall query describe the work"


def test_query_is_the_opening_of_the_session_state(hook: Harness, capsys) -> None:
    hook.seed("2026-09-29T20:30:00+00:00", content="Porting the importer\n  to the new schema")
    hook.run(capsys, branch_context=BRANCH_CONTEXT)
    assert hook.calls[0]["initial_context"] == "Porting the importer to the new schema"


def test_query_takes_only_the_head_of_a_long_session_state(hook: Harness, capsys) -> None:
    """The opening names the work; the detail after it dilutes the match."""
    content: str = " ".join(f"word{i:03d}" for i in range(200))
    hook.seed("2026-09-29T20:30:00+00:00", content=content)
    hook.run(capsys)
    query: str = hook.calls[0]["initial_context"]
    assert 250 < len(query) <= 300
    assert content.startswith(query + " ")  # cut between words, never inside one


def test_query_falls_back_to_the_topic_branch(hook: Harness, capsys) -> None:
    hook.run(capsys, branch_context=BRANCH_CONTEXT + " \n")
    assert hook.calls[0]["initial_context"] == BRANCH_CONTEXT


def test_query_is_empty_without_session_state_or_topic_branch(hook: Harness, capsys) -> None:
    hook.run(capsys)
    assert hook.calls[0]["initial_context"] == ""


@pytest.mark.parametrize("content", ["", " \n "], ids=["empty", "blank"])
def test_blank_session_state_falls_back_to_the_topic_branch(
    hook: Harness, capsys, content: str
) -> None:
    hook.seed("2026-09-29T20:30:00+00:00", content=content)
    hook.run(capsys, branch_context=BRANCH_CONTEXT)
    assert hook.calls[0]["initial_context"] == BRANCH_CONTEXT


def test_failed_lookup_falls_back_to_the_topic_branch(hook: Harness, capsys) -> None:
    def boom(conn: Any, project_dir: Any) -> Any:
        raise RuntimeError("disk on fire")

    hook.mp.setattr(queries, "get_latest_session_state", boom, raising=False)
    hook.run(capsys, branch_context=BRANCH_CONTEXT)
    assert hook.calls[0]["initial_context"] == BRANCH_CONTEXT


# ---------------------------------------------------------------------------
# Session checkpoints stay out of the sections (issue #63). The newest one is
# printed in full under "Last session-state"; the others are older versions of
# the same thing, and they are what a session-state query matches best.
# ---------------------------------------------------------------------------

CHECKPOINT_TAGS: tuple[str, ...] = ("session-state", "kind:session-state", "precompact")


def test_the_engine_marks_a_session_state_with_the_same_tags() -> None:
    """The hook spells the tags out, so a tag added to the engine's set must be added here and there."""
    assert set(queries.SESSION_STATE_TAGS) == set(CHECKPOINT_TAGS)


@pytest.mark.parametrize("tag", CHECKPOINT_TAGS)
def test_checkpoint_rows_are_left_out_of_the_project_section(
    hook: Harness, capsys, tag: str
) -> None:
    hook.results = [_rr("c1", "project", "OLDCHECKPOINT", ["area:x", tag]),
                    _rr("p1", "project", "PLAINPROJECT", ["area:x"])]
    text: str = hook.run(capsys)
    assert "OLDCHECKPOINT" not in text
    assert "## Top project memories\n- PLAINPROJECT" in text


@pytest.mark.parametrize("tag", CHECKPOINT_TAGS)
@pytest.mark.parametrize(("row_type", "heading"), [
    ("lesson", "## Top lessons for this project"),
    ("user", "## User preferences / feedback"),
    ("feedback", "## User preferences / feedback"),
])
def test_a_checkpoint_tag_never_hides_a_lesson_or_a_preference(
    hook: Harness, capsys, tag: str, row_type: str, heading: str
) -> None:
    """Durable lessons and preferences carry these tags too; only `project` rows are checkpoints."""
    hook.results = [_rr("d1", row_type, "DURABLEROW", [tag])]
    text: str = hook.run(capsys)
    assert f"{heading}\n- DURABLEROW" in text


def test_sections_still_fill_when_checkpoints_lead_the_ranking(hook: Harness, capsys) -> None:
    """Ten of the first fifteen rows were checkpoints in the issue #63 replay."""
    checkpoints = [_rr(f"c{i}", "project", f"CHECKPOINT{i}", ["session-state"]) for i in range(10)]
    wanted = ([_rr(f"p{i}", "project", f"PROJECT{i}") for i in range(3)]
              + [_rr(f"l{i}", "lesson", f"LESSON{i}") for i in range(5)]
              + [_rr(f"f{i}", "feedback", f"PREFERENCE{i}") for i in range(3)])
    beyond_the_caps = [_rr("p3", "project", "PROJECT3"), _rr("l5", "lesson", "LESSON5"),
                       _rr("f3", "feedback", "PREFERENCE3")]
    hook.results = checkpoints + wanted + beyond_the_caps

    text: str = hook.run(capsys)

    assert "CHECKPOINT" not in text
    for row in wanted:
        assert f"- {row['content']}\n" in text
    for row in beyond_the_caps:
        assert row["content"] not in text


def test_header_counts_the_rows_shown_not_the_rows_recalled(hook: Harness, capsys) -> None:
    """Recall returns more rows than the block prints; the reader has only the printed ones."""
    hook.results = [_rr("c1", "project", "OLDCHECKPOINT", ["session-state"]),
                    _rr("p1", "project", "PLAINPROJECT"), _rr("l1", "lesson", "LESSONROW")]
    text: str = hook.run(capsys)
    assert f"Scoped to `project_dir={CWD}`. 2 memories shown below, of 3 recalled.\n" in text


def test_project_rows_are_not_labelled_recent(hook: Harness, capsys) -> None:
    """The bucket is in ranked order; nothing sorts it by date (issue #60)."""
    hook.results = [_rr("p1", "project", "PROJECTROW")]
    text: str = hook.run(capsys)
    assert "## Top project memories\n- PROJECTROW" in text
    assert "Recent project memories" not in text


def test_found_renders_utc_label_and_fence(hook: Harness, capsys) -> None:
    """Pre-change: section came from ranked recall with an unconverted label."""
    hook.seed("2026-09-29T22:30:00+02:00")
    text: str = hook.run(capsys)
    assert f"{HDR}  (2026-09-29 20:30 UTC, importance 7.5)\n```\nresume body\n```" in text
    assert "mechanical floor" not in text


def test_mechanical_floor_note_iff_tagged(hook: Harness, capsys) -> None:
    hook.seed("2026-09-29T20:30:00+00:00", tags=["session-state", "mechanical-floor"])
    assert "mechanical floor" in hook.run(capsys)


def test_calendar_edge_label_falls_back_to_raw_string(hook: Harness, capsys) -> None:
    """UTC conversion overflows at year 1: raw value, no 'UTC' suffix."""
    hook.seed("0001-01-01T00:00:00+00:01")
    assert f"{HDR}  (0001-01-01T00:00:00+00:01, importance 7.5)" in hook.run(capsys)


def test_none_state(hook: Harness, capsys) -> None:
    text: str = hook.run(capsys)
    assert f"{HDR}\nNo session-state memory is recorded for this project_dir yet." in text


def test_unavailable_state_and_no_pick_from_recall(hook: Harness, capsys) -> None:
    hook.mp.delattr(queries, "get_latest_session_state", raising=False)
    hook.results = [_rr("s", "project", "STATEBODY", ["session-state"])]
    text: str = hook.run(capsys)
    assert (f"{HDR}\nUnavailable: the running johnny-five server predates "
            "get_latest_session_state. Rebuild the image and recreate the container.") in text
    assert f"{HDR}  (" not in text


def test_error_state(hook: Harness, capsys) -> None:
    def boom(conn: Any, project_dir: Any) -> Any:
        raise RuntimeError("disk on fire")

    hook.mp.setattr(queries, "get_latest_session_state", boom, raising=False)
    text: str = hook.run(capsys)
    assert (f"{HDR}\nLookup failed (disk on fire). "
            "Call memory_search with tags=['session-state'] manually.") in text


def test_suppression_is_by_id_only(hook: Harness, capsys) -> None:
    """Pins current behaviour (it also passes on the old hook): only the rendered
    row is suppressed; a different session-state-tagged lesson still shows."""
    hook.seed("2026-09-29T20:30:00+00:00", content="RESUMEBODY")
    hook.results = [_rr("r1", "project", "RESUMEBODY", ["session-state"]),
                    _rr("l2", "lesson", "LESSONSS", ["kind:session-state"])]
    text: str = hook.run(capsys)
    assert text.count("RESUMEBODY") == 1
    assert "LESSONSS" in text.split("## Top lessons for this project", 1)[1]


def test_empty_recall_message_unchanged(hook: Harness, capsys) -> None:
    hook.results = []
    assert hook.run(capsys) == (
        "session-start-recall: johnny-five reachable but no memories for "
        f"project_dir={CWD!r} yet. Store insights as you learn them.")


def test_blank_cwd_emits_single_json_with_none_state(hook: Harness, capsys) -> None:
    """A blank project_dir skips the lookup (None) and still emits one JSON object."""
    text: str = hook.run(capsys, "")
    assert hook.calls[0]["initial_context"] == ""
    assert f"{HDR}\nNo session-state memory is recorded for this project_dir yet." in text


def test_worktree_note_iff_session_root(hook: Harness, capsys) -> None:
    hook.seed("2026-09-29T20:30:00+00:00")
    note: str = "every checkout of this project shares one session-state"
    assert note in hook.run(capsys, root="/wt/checkout")
    assert note not in hook.run(capsys)


def test_connection_closed_after_successful_lookup(hook: Harness, capsys) -> None:
    hook.seed("2026-09-29T20:30:00+00:00")
    hook.run(capsys)
    assert [c.closed for c in hook.opened] == [1]


def test_connection_closed_after_raising_lookup(hook: Harness, capsys) -> None:
    def boom(conn: Any, project_dir: Any) -> Any:
        raise RuntimeError("disk on fire")

    hook.mp.setattr(queries, "get_latest_session_state", boom, raising=False)
    hook.run(capsys)
    assert [c.closed for c in hook.opened] == [1]


def test_invalid_iso_created_at_renders_raw_string(hook: Harness, capsys) -> None:
    """ValueError path (distinct from the OverflowError calendar-edge case)."""
    hook.seed("not-a-date")
    assert f"{HDR}  (not-a-date, importance 7.5)" in hook.run(capsys)


def test_worktree_note_absent_in_none_state(hook: Harness, capsys) -> None:
    """The note belongs to a rendered resume block, not to the none state."""
    text: str = hook.run(capsys, root="/wt/checkout")
    assert "No session-state memory is recorded" in text
    assert "every checkout of this project shares one session-state" not in text


def test_same_content_different_id_row_still_shown(hook: Harness, capsys) -> None:
    """Suppression keys on id: identical content under another id is a different memory."""
    hook.seed("2026-09-29T20:30:00+00:00", content="SAMEBODY")
    hook.results = [_rr("other", "lesson", "SAMEBODY")]
    text: str = hook.run(capsys)
    assert "SAMEBODY" in text.split("## Top lessons for this project", 1)[1]


def test_same_id_different_content_row_is_suppressed(hook: Harness, capsys) -> None:
    hook.seed("2026-09-29T20:30:00+00:00", content="RESUMEBODY")
    hook.results = [_rr("r1", "project", "STALEVERSION")]
    text: str = hook.run(capsys)
    assert "RESUMEBODY" in text
    assert "STALEVERSION" not in text


@pytest.mark.parametrize("row_type", ["project", "lesson", "user", "feedback"])
def test_same_id_row_suppressed_for_every_type(hook: Harness, capsys, row_type: str) -> None:
    """The guard is id-only: no recalled row type may repeat the resume row."""
    hook.seed("2026-09-29T20:30:00+00:00", content="RESUMEBODY")
    hook.results = [_rr("r1", row_type, "RESUMEBODY")]
    assert hook.run(capsys).count("RESUMEBODY") == 1


def test_naive_created_at_label_is_utc(hook: Harness, capsys) -> None:
    """A naive timestamp is UTC, not the raw-string fallback."""
    hook.seed("2026-09-29T21:30:00")
    assert f"{HDR}  (2026-09-29 21:30 UTC, importance 7.5)" in hook.run(capsys)


def test_resume_shows_newest_of_repeated_snapshot_stores(hook: Harness, capsys) -> None:
    """Issue #46: look-alike snapshots merged into the first, and the resume
    rendered that first (oldest) snapshot under the first snapshot's time."""
    conn = sqlite3.connect(str(hook.db))
    conn.row_factory = sqlite3.Row
    with patch("claude_memory.lifecycle.dedup.search_vec", side_effect=every_row_is_near):
        for step in range(3):
            store_with_dedup(
                conn=conn,
                encoder=MockEncoder(dim=384),
                content=f"SNAPSHOT-{step}",
                type="project",
                tags=["session-state", "precompact", "mechanical-floor"],
                importance=7.0,
                project_dir=CWD,
            )
    conn.commit()
    newest_created: str = conn.execute(
        "SELECT created_at FROM memories WHERE content = 'SNAPSHOT-2'"
    ).fetchone()["created_at"]
    conn.close()

    text: str = hook.run(capsys)
    label: str = datetime.fromisoformat(newest_created).strftime("%Y-%m-%d %H:%M UTC")
    assert f"{HDR}  ({label}, importance 7.0)\n```\nSNAPSHOT-2\n```" in text
    assert "SNAPSHOT-0" not in text
    assert "SNAPSHOT-1" not in text


# ---------------------------------------------------------------------------
# The recall goes to the memory server that is already running (issue #68).
# The session-state lookup stays a direct read of the database: the server has
# no tool for it.
# ---------------------------------------------------------------------------


def test_recall_asks_the_running_server(hook: Harness, capsys) -> None:
    hook.seed("2026-09-29T20:30:00+00:00", content="Porting the importer")
    with StubMemoryServer() as server:
        server.results["memory_recall"] = {"results": [_rr("s1", "lesson", "FROMSERVER")]}
        hook.mp.setenv("J5_SERVER_URL", server.url)
        text: str = hook.run(capsys)

    assert server.calls == [{
        "name": "memory_recall",
        "arguments": {"project_dir": CWD, "initial_context": "Porting the importer", "top_k": 40},
    }]
    assert hook.calls == []  # the model-loading path was not taken
    assert "- FROMSERVER" in text
    assert f"{HDR}  (2026-09-29 20:30 UTC, importance 7.5)" in text


def test_session_start_prints_the_same_by_either_path(hook: Harness, capsys) -> None:
    rows = [_rr("c1", "project", "OLDCHECKPOINT", ["session-state"]), _rr("p1", "project", "PROJECTROW"),
            _rr("l1", "lesson", "LESSONROW"), _rr("f1", "feedback", "PREFERENCEROW")]
    hook.seed("2026-09-29T20:30:00+00:00", content="Porting the importer")
    hook.results = rows
    in_this_process: str = hook.run(capsys)
    with StubMemoryServer() as server:
        server.results["memory_recall"] = {"results": rows}
        hook.mp.setenv("J5_SERVER_URL", server.url)
        through_server: str = hook.run(capsys)

    assert through_server == in_this_process
    assert "LESSONROW" in through_server


@pytest.mark.parametrize("mode", ["http-500", "garbage", "tool-error"])
def test_recall_falls_back_when_the_server_fails(hook: Harness, capsys, mode: str) -> None:
    with StubMemoryServer() as server:
        server.mode = mode
        hook.mp.setenv("J5_SERVER_URL", server.url)
        text: str = hook.run(capsys)

    assert len(server.calls) == 1
    assert [call["top_k"] for call in hook.calls] == [40]
    assert "## Top lessons for this project" in text

