"""Fills in the vectors of memories that were not stored by this code (issue #91).

Storing or updating a memory indexes it in the same transaction. What is left
for this module is everything written another way: a database from before pieces
existed, an import, or a script that wrote the content itself. The server works
through those once, in the background, each time it starts. Until a memory's
turn comes, search finds it as before, by its opening and its words.
"""

from __future__ import annotations

import sqlite3

from claude_memory.db.queries import memories_to_index, replace_pieces, replace_vector
from claude_memory.embeddings.encoder import EmbeddingEncoder


def index_waiting_memories(
    conn: sqlite3.Connection,
    encoder: EmbeddingEncoder,
    limit: int = 16,
) -> int:
    """Index up to *limit* memories, commit, and return how many were looked at.

    0 means nothing is waiting. The slow part, encoding, runs before the write
    transaction opens, so other sessions can keep writing meanwhile. If one of
    them changed or deleted a memory in that time, its vectors are not stored
    here: they describe text that is gone, and the memory is still waiting.

    The memory's own vector is made again as well. A script that wrote the text
    without the vector left the old one in place, or none at all.
    """
    waiting: list[tuple[str, str]] = memories_to_index(conn, limit)
    if not waiting:
        return 0
    encoded: list[tuple[str, str, list[float], list[list[float]]]] = [
        (memory_id, content, encoder.encode(content), encoder.encode_pieces(content))
        for memory_id, content in waiting
    ]

    conn.execute("BEGIN IMMEDIATE")
    try:
        for memory_id, content, vector, pieces in encoded:
            row = conn.execute(
                "SELECT content FROM memories WHERE id = ?", (memory_id,),
            ).fetchone()
            if row is not None and row["content"] == content:
                replace_vector(conn, memory_id, vector)
                replace_pieces(conn, memory_id, pieces)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return len(waiting)
