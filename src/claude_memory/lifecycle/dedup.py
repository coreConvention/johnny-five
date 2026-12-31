"""Near-duplicate detection and merge-on-store for memories."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from ulid import ULID

from claude_memory.db.queries import (
    SESSION_STATE_TAGS,
    MemoryRecord,
    get_memory,
    insert_memory,
    replace_pieces,
    replace_vector,
    search_vec,
    update_memory,
)
from claude_memory.embeddings.encoder import EmbeddingEncoder
from claude_memory.scope import is_exact_scope_match


@dataclass
class DedupResult:
    """Outcome of a :func:`store_with_dedup` call."""

    action: str  # "inserted" | "merged" | "replaced"
    memory_id: str
    merged_with: str | None = None
    # The archived snapshot a "replaced" store took the place of.
    superseded: str | None = None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _is_session_state(tags: list[str]) -> bool:
    """Return whether *tags* mark a session-state snapshot."""
    return any(tag in SESSION_STATE_TAGS for tag in tags)


# Separates a record's first version from text later merged into it. It is
# distinctive on purpose: a bare "---" is also a markdown rule inside stored
# text, and trimming must never mistake part of the first version for an old
# addition. Records merged before this marker existed (with "---" or "Also:")
# hold no marker, so their whole text counts as the first version and is kept.
_MERGE_MARKER: str = "\n\n--- merged update ---\n\n"

_WHITESPACE: re.Pattern[str] = re.compile(r"\s+")


def _normalize(text: str) -> str:
    """Collapse whitespace so containment ignores formatting-only differences."""
    return _WHITESPACE.sub(" ", text).strip()


def _merge_content(existing: str, new: str, max_chars: int) -> str:
    """Merge *new* content into *existing*, keeping the result bounded.

    - *new* already contained in *existing* (identical or a substring): the
      record is returned unchanged, so a recurring identical store is a no-op.
    - *existing* contained in *new*: *new* already says everything the record
      did, so it replaces it instead of repeating it.
    - Otherwise *new* is appended after :data:`_MERGE_MARKER`. The first version
      is always kept and the newest addition always survives; earlier additions
      are dropped oldest-first once the total would exceed *max_chars*.

    The result is at most ``max(max_chars, len(first version) +
    len(_MERGE_MARKER) + len(new))`` characters, however many merges happen.
    """
    normalized_existing: str = _normalize(existing)
    normalized_new: str = _normalize(new)
    if normalized_new in normalized_existing:
        return existing
    if normalized_existing in normalized_new:
        return new

    first, *additions = existing.split(_MERGE_MARKER)
    kept: list[str] = [new]
    budget: int = max_chars - len(first) - len(_MERGE_MARKER) - len(new)
    for addition in reversed(additions):
        cost: int = len(_MERGE_MARKER) + len(addition)
        if cost > budget:
            break
        kept.insert(0, addition)
        budget -= cost
    return _MERGE_MARKER.join([first, *kept])


def _may_merge_into(record: MemoryRecord, project_dir: str | None, session_state: bool) -> bool:
    """Whether a new text of this project and kind may be merged into *record*.

    It needs the same exact project scope and the same kind: a session-state
    snapshot only matches another snapshot, and any other memory only matches a
    non-snapshot. Otherwise a note could be appended into a snapshot that the
    next snapshot then archives, and a snapshot merged into a note would tag
    that note as session-state (issue #46).

    An archived row never matches: the merge sets ``tier="hot"``, so merging
    into one would bring a forgotten or superseded memory back (issue #48).
    """
    return (
        record.tier != "archived"
        and is_exact_scope_match(record.project_dir, project_dir)
        and _is_session_state(record.tags) == session_state
    )


def _find_near_duplicate(
    conn: sqlite3.Connection,
    embedding: list[float],
    project_dir: str | None,
    dedup_threshold: float,
    session_state: bool,
) -> MemoryRecord | None:
    """Find the nearest duplicate :func:`_may_merge_into` allows, without foreign-candidate starvation."""
    candidate_limit: int = 5
    while True:
        candidates: list[tuple[str, float]] = search_vec(
            conn,
            embedding,
            top_k=candidate_limit,
        )

        for candidate_id, distance in candidates:
            if distance >= dedup_threshold:
                return None

            existing: MemoryRecord | None = get_memory(conn, candidate_id)
            if existing is not None and _may_merge_into(existing, project_dir, session_state):
                return existing

        if len(candidates) < candidate_limit:
            return None

        # All returned candidates were near-duplicates that cannot match
        # (archived, another kind, or in an incompatible scope). Expand until
        # the ordered result set reaches the threshold or is exhausted.
        candidate_limit *= 2


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def store_with_dedup(
    conn: sqlite3.Connection,
    encoder: EmbeddingEncoder,
    content: str,
    type: str,
    tags: list[str] | None = None,
    importance: float = 5.0,
    project_dir: str | None = None,
    source_session: str | None = None,
    metadata: dict | None = None,
    dedup_threshold: float = 0.15,
    merge_max_chars: int = 4000,
) -> DedupResult:
    """Store a memory with near-duplicate detection.

    Workflow
    -------
    1. Generate an embedding for *content*.
    2. Search for near-duplicates in the same exact project scope whose cosine
       distance is below *dedup_threshold*, among live rows of the same kind
       (session-state snapshot or not; see :func:`_find_near_duplicate`).
    3. **If a duplicate is found** — merge the new content into the
       existing memory (see :func:`_merge_content`), union its tags and
       metadata, and update the record in-place.  Only when the merge
       changed the text is importance bumped by 1.0 (capped at 10.0) and
       the merged text re-embedded; text the record already contains
       leaves both untouched.
       A session-state snapshot is never merged: it is inserted as a fresh
       record that supersedes the earlier snapshot, which is archived.  The
       resume shows the newest snapshot by ``created_at``, and a merge would
       leave that at the first snapshot's time (issue #46).
    4. **If no duplicate** — generate a new ULID and insert a fresh
       record.

    Parameters
    ----------
    conn:
        Open SQLite connection (sqlite-vec extension must be loaded).
    encoder:
        An :class:`EmbeddingEncoder` used to produce embedding vectors.
    content:
        The textual content of the memory to store.
    type:
        Memory type — one of ``user``, ``feedback``, ``project``,
        ``reference``, ``lesson``.
    tags:
        Optional list of string tags for categorisation.
    importance:
        Initial importance score (0.0–10.0, default 5.0).
    project_dir:
        Optional project directory this memory belongs to.
    source_session:
        Optional identifier for the Claude session that produced this
        memory.
    metadata:
        Arbitrary JSON-serialisable metadata dict.
    dedup_threshold:
        Maximum cosine distance (1 − similarity) to consider two
        memories as near-duplicates.  Lower values are stricter.
    merge_max_chars:
        Size limit for a merged record.  Past it, the oldest merged
        additions are dropped; the first version and the newest addition
        are always kept.

    Returns
    -------
    DedupResult
        Describes whether a new record was inserted, an existing one was
        merged, or an earlier snapshot was replaced.
    """
    embedding: list[float] = encoder.encode(content)
    snapshot: bool = _is_session_state(tags or [])

    # -- Step 1: look for near-duplicates via vector search ----------------
    existing: MemoryRecord | None = _find_near_duplicate(
        conn,
        embedding,
        project_dir,
        dedup_threshold,
        snapshot,
    )

    if existing is not None and not snapshot:
        # -- Merge into existing record ------------------------------------
        merged_content: str = _merge_content(existing.content, content, merge_max_chars)
        content_changed: bool = merged_content != existing.content
        if content_changed:
            # Encoded before the write lock is taken, so other sessions can keep
            # writing meanwhile.
            merged_embedding: list[float] = encoder.encode(merged_content)
            merged_pieces: list[list[float]] = encoder.encode_pieces(merged_content)

        # In that time another session or the dashboard may have changed the
        # memory. From here on nobody can, so what is read now is what the merge
        # is written over (issue #93).
        own_transaction: bool = not conn.in_transaction
        if own_transaction:
            conn.execute("BEGIN IMMEDIATE")
        current: MemoryRecord | None = get_memory(conn, existing.id)
        if (
            current is not None
            and current.content == existing.content
            and _may_merge_into(current, project_dir, snapshot)
        ):
            current_tags: list[str] = (
                json.loads(current.tags) if isinstance(current.tags, str) else (current.tags or [])
            )
            current_meta: dict = (
                json.loads(current.metadata) if isinstance(current.metadata, str) else (current.metadata or {})
            )
            fields: dict[str, object] = {
                # Union of the stored and the new ones, preserving order.
                "tags": list(dict.fromkeys(current_tags + (tags or []))),
                "metadata": {**current_meta, **(metadata or {})},
                "tier": "hot",
            }
            if content_changed:
                # Only new text earns the bump: a scheduled writer repeating itself
                # would otherwise climb to 10 in five runs (issue #45).
                fields["content"] = merged_content
                fields["importance"] = min(current.importance + 1.0, 10.0)
            update_memory(conn, current.id, **fields)
            if content_changed:
                replace_vector(conn, current.id, merged_embedding)
                replace_pieces(conn, current.id, merged_pieces)

            return DedupResult(
                action="merged",
                memory_id=current.id,
                merged_with=current.id,
            )
        # It was edited, archived, moved or deleted. Writing the merge would undo
        # that, and dropping the new text would lose it, so the new text becomes
        # a memory of its own.
        if own_transaction:
            conn.rollback()
        existing = None

    # -- Step 2: no duplicate, or a snapshot replacing one — insert ---------
    superseded: str | None = existing.id if existing is not None else None
    memory_id: str = str(ULID())
    now: str = datetime.now(timezone.utc).isoformat()

    record = MemoryRecord(
        id=memory_id,
        content=content,
        summary=None,
        type=type,
        tags=tags or [],
        created_at=now,
        updated_at=now,
        last_accessed=now,
        access_count=0,
        importance=importance,
        tier="hot",
        project_dir=project_dir,
        source_session=source_session,
        supersedes=superseded,
        consolidated_from=[],
        metadata=metadata or {},
    )

    pieces: list[list[float]] = encoder.encode_pieces(content)
    insert_memory(conn, record, embedding)
    replace_pieces(conn, memory_id, pieces)

    if superseded is not None:
        update_memory(conn, superseded, tier="archived")
        return DedupResult(action="replaced", memory_id=memory_id, superseded=superseded)

    return DedupResult(action="inserted", memory_id=memory_id)
