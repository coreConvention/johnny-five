"""DDL definitions and migration logic for claude-memory."""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 1

# Default embedding dimension matches all-MiniLM-L6-v2.
_DEFAULT_EMBEDDING_DIM = 384


def get_schema_sql(embedding_dim: int = _DEFAULT_EMBEDDING_DIM) -> str:
    """Return the full DDL for the claude-memory database.

    Parameters
    ----------
    embedding_dim:
        Dimensionality of the embedding vectors stored in *memories_vec*.
        Must match the sentence-transformer model in use.
    """
    return f"""\
-- ── Core table ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS memories (
    id                TEXT PRIMARY KEY,
    content           TEXT NOT NULL,
    summary           TEXT,
    type              TEXT NOT NULL CHECK (type IN ('user', 'feedback', 'project', 'reference', 'lesson')),
    tags              TEXT DEFAULT '[]',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    last_accessed     TEXT NOT NULL,
    access_count      INTEGER DEFAULT 0,
    importance        REAL DEFAULT 5.0 CHECK (importance >= 0.0 AND importance <= 10.0),
    tier              TEXT DEFAULT 'hot' CHECK (tier IN ('hot', 'warm', 'cold', 'archived')),
    project_dir       TEXT,
    source_session    TEXT,
    supersedes        TEXT,
    consolidated_from TEXT DEFAULT '[]',
    metadata          TEXT DEFAULT '{{}}'
);

-- ── Full-text search ────────────────────────────────────────────────────
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content,
    summary,
    tags,
    content='memories',
    content_rowid='rowid'
);

-- FTS sync triggers: keep memories_fts in lockstep with memories.
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts (rowid, content, summary, tags)
    VALUES (NEW.rowid, NEW.content, NEW.summary, NEW.tags);
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts (memories_fts, rowid, content, summary, tags)
    VALUES ('delete', OLD.rowid, OLD.content, OLD.summary, OLD.tags);
END;

CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts (memories_fts, rowid, content, summary, tags)
    VALUES ('delete', OLD.rowid, OLD.content, OLD.summary, OLD.tags);
    INSERT INTO memories_fts (rowid, content, summary, tags)
    VALUES (NEW.rowid, NEW.content, NEW.summary, NEW.tags);
END;

-- ── Vector search (sqlite-vec) ──────────────────────────────────────────
CREATE VIRTUAL TABLE IF NOT EXISTS memories_vec USING vec0(
    id TEXT PRIMARY KEY,
    embedding float[{embedding_dim}]
);

-- ── Pieces of long memories (issue #91) ─────────────────────────────────
-- The model reads only the start of a long text, so memories_vec holds a vector
-- of each memory's opening. These hold vectors of windows over the whole text.
-- memories_vec stays one vector per memory: near-duplicate detection and the
-- graph compare whole memories, and one shared paragraph must not merge two.
--
-- This is an ordinary table on purpose. sqlite-vec compares a query with every
-- vector it holds, so a vec0 table would be no faster here, and a trigger that
-- touches one fails on a connection without the extension: any script that
-- updates or deletes a memory with plain SQLite would stop working.
CREATE TABLE IF NOT EXISTS memory_pieces (
    id        INTEGER PRIMARY KEY,
    memory_id TEXT NOT NULL,
    embedding BLOB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memory_pieces_memory_id
    ON memory_pieces (memory_id);

-- The memories that are done, short ones without any piece included.
CREATE TABLE IF NOT EXISTS memories_indexed (
    memory_id TEXT PRIMARY KEY
);

-- Triggers, not callers, drop a memory's pieces when its text changes or it is
-- deleted. A script that knows only the older tables then cannot leave vectors
-- of removed text behind, and the server's next start indexes the new text.
-- OR REPLACE removes the row that is in the way without running a DELETE trigger,
-- so the ones on INSERT and UPDATE clear the new id as well.
CREATE TRIGGER IF NOT EXISTS memories_pieces_ai AFTER INSERT ON memories BEGIN
    DELETE FROM memory_pieces WHERE memory_id = NEW.id;
    DELETE FROM memories_indexed WHERE memory_id = NEW.id;
END;

CREATE TRIGGER IF NOT EXISTS memories_pieces_ad AFTER DELETE ON memories BEGIN
    DELETE FROM memory_pieces WHERE memory_id = OLD.id;
    DELETE FROM memories_indexed WHERE memory_id = OLD.id;
END;

CREATE TRIGGER IF NOT EXISTS memories_pieces_au AFTER UPDATE OF id, content ON memories
WHEN NEW.content IS NOT OLD.content OR NEW.id IS NOT OLD.id BEGIN
    DELETE FROM memory_pieces WHERE memory_id IN (OLD.id, NEW.id);
    DELETE FROM memories_indexed WHERE memory_id IN (OLD.id, NEW.id);
END;

-- ── Indexes ─────────────────────────────────────────────────────────────
CREATE INDEX IF NOT EXISTS idx_memories_type_importance
    ON memories (type, importance);

CREATE INDEX IF NOT EXISTS idx_memories_tier
    ON memories (tier);

CREATE INDEX IF NOT EXISTS idx_memories_project_dir
    ON memories (project_dir);

CREATE INDEX IF NOT EXISTS idx_memories_last_accessed
    ON memories (last_accessed);

CREATE INDEX IF NOT EXISTS idx_memories_created_at
    ON memories (created_at);

CREATE INDEX IF NOT EXISTS idx_memories_supersedes
    ON memories (supersedes);

-- ── Schema version tracking ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);
"""


def initialize_db(
    conn: sqlite3.Connection,
    embedding_dim: int = _DEFAULT_EMBEDDING_DIM,
) -> None:
    """Create all tables, indexes, and triggers if they don't already exist.

    The caller is responsible for loading the sqlite-vec extension *before*
    calling this function (see :func:`connection.get_connection`).

    Parameters
    ----------
    conn:
        An open SQLite connection with the sqlite-vec extension loaded.
    embedding_dim:
        Dimensionality of embedding vectors — must match the model.
    """
    ddl: str = get_schema_sql(embedding_dim)
    conn.executescript(ddl)

    # Ensure the schema_version row exists.
    row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO schema_version (version) VALUES (?)",
            (SCHEMA_VERSION,),
        )
        conn.commit()
