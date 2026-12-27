"""Archived memories must not take places in the candidate pools (issue #79).

``rerank`` has always dropped archived rows, but only after the pools were
drawn. An archived close match therefore used up a place and returned nothing.
At session start that emptied the relevance half of recall: the query is the
newest session-state, its best matches are older ones, and those are archived.

The vector tests run the real sqlite-vec, because the condition has to hold
inside its nearest-neighbour query, before the limit.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from claude_memory.db.queries import insert_memory, search_fts, search_vec
from claude_memory.retrieval.search import (
    _CANDIDATE_POOL_MULTIPLIER,
    recall_session_memories,
    search_memories,
)

from tests.test_tag_filter import _AxisEncoder, _make_record, _near, _real_vec_connection, _unit

PROJECT: str = "/projects/example"
TOP_K: int = 2
POOL: int = TOP_K * _CANDIDATE_POOL_MULTIPLIER


def _add(conn: sqlite3.Connection, id: str, content: str, embedding: list[float], tier: str = "hot") -> None:
    record = _make_record(id, tags=[])
    record.content = content
    record.tier = tier
    record.importance = 5.0  # below the always-load bar, which has its own pool
    record.project_dir = PROJECT
    insert_memory(conn, record, embedding)


@pytest.fixture()
def crowded(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """More archived close matches than the pool has places, and one live match."""
    conn = _real_vec_connection(tmp_path / "vec.db")
    for i in range(POOL + 2):
        _add(conn, f"archived-{i}", f"filler{i}", _near(1, 0.01 * (i + 1)), tier="archived")
    _add(conn, "live", "unrelated", _near(1, 0.9))
    conn.commit()
    yield conn
    conn.close()


def _search(conn: sqlite3.Connection) -> list[str]:
    found = search_memories(
        conn, _AxisEncoder(), query="lookup phrase", project_dir=PROJECT,  # type: ignore[arg-type]
        top_k=TOP_K, update_access_on_retrieve=False,
    )
    return [r.memory.id for r in found]


def _recall(conn: sqlite3.Connection) -> list[str]:
    found = recall_session_memories(
        conn, _AxisEncoder(), project_dir=PROJECT, initial_context="lookup phrase",  # type: ignore[arg-type]
        top_k=TOP_K, update_access_on_retrieve=False,
    )
    return [r.memory.id for r in found]


@pytest.mark.parametrize("read", [_search, _recall])
def test_archived_close_matches_do_not_hide_a_live_one(
    crowded: sqlite3.Connection, read: Callable[[sqlite3.Connection], list[str]],
) -> None:
    assert read(crowded) == ["live"]


@pytest.mark.parametrize(
    "scope", [{}, {"project_dir": PROJECT}, {"project_dir": PROJECT, "recall_scope": True}],
    ids=["everything", "read-scope", "recall-scope"],
)
class TestEveryScope:
    def test_vector_pool(self, crowded: sqlite3.Connection, scope: dict) -> None:
        assert [id for id, _ in search_vec(crowded, _unit(0), top_k=POOL, **scope)] == ["live"]

    def test_full_text_pool(self, db_conn: sqlite3.Connection, scope: dict) -> None:
        for i in range(POOL + 2):
            _add(db_conn, f"archived-{i}", "needle needle needle", _unit(0), tier="archived")
        _add(db_conn, "live", "one needle among many other words in a longer text", _unit(0))
        assert [id for id, _ in search_fts(db_conn, "needle", top_k=POOL, **scope)] == ["live"]
