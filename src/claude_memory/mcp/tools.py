"""MCP tool definitions for claude-memory.

Each tool is an async function that manages its own database connection
and returns a plain dict suitable for JSON serialization.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict

from claude_memory.config import MemorySettings, get_settings
from claude_memory.db.connection import get_connection
from claude_memory.db.queries import (
    MemoryRecord,
    content_sha256,
    delete_memory,
    get_memory,
    get_stats,
    list_memories,
    replace_pieces,
    replace_vector,
    update_memory,
)
from claude_memory.embeddings.encoder import EmbeddingEncoder, get_encoder
from claude_memory.lifecycle.aging import AgingReport, run_aging_cycle
from claude_memory.lifecycle.consolidation import (
    ConsolidationReport,
    apply_reconciliation,
    find_reconciliation_candidates,
    run_consolidation,
)
from claude_memory.lifecycle.dedup import DedupResult, store_with_dedup
from claude_memory.retrieval.scorer import ScoringWeights, favour_match
from claude_memory.retrieval.search import (
    SearchResult,
    recall_session_memories,
    search_memories,
)
from claude_memory.scope import is_exact_scope_match


# The longest memory or search text a call may send. Encoding runs in the server's
# event loop, about 1.4 s at this length, and every other session waits for it.
MAX_TEXT_CHARS: int = 100_000


class TextTooLong(ValueError):
    """A memory or search text is longer than :data:`MAX_TEXT_CHARS`."""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _refuse_too_long(text: str, name: str) -> None:
    """Raise :class:`TextTooLong` if *text*, the argument called *name*, is over the limit.

    Checked here, where both the MCP server and the HTTP API pass, and not in
    their schemas: a schema error repeats the whole text in its message.
    """
    if len(text) > MAX_TEXT_CHARS:
        raise TextTooLong(
            f"{name} has {len(text):,} characters; at most {MAX_TEXT_CHARS:,} are accepted. "
            "Nothing was done. Shorten it, or split it into several."
        )


def _get_deps() -> tuple[sqlite3.Connection, EmbeddingEncoder, MemorySettings]:
    """Return a (connection, encoder, settings) triple.

    Each tool call creates its own connection so that concurrent requests
    cannot interfere with each other.
    """
    settings: MemorySettings = get_settings()
    conn: sqlite3.Connection = get_connection(
        settings.resolve_db_path(), settings.embedding_dim,
    )
    encoder: EmbeddingEncoder = get_encoder(settings.model_name)
    return conn, encoder, settings


def _weights_from_settings(settings: MemorySettings) -> ScoringWeights:
    """Build :class:`ScoringWeights` from the current settings.

    Includes ``kappa`` (keyword-boost weight, production default 0.30) and
    ``recency_decay`` (retrieval-time per-day decay rate, default 0.01 ~ 69-day
    half-life; lower values like 0.002 extend effective memory lifetime toward
    ~1 year for long-retention deployments).
    """
    return ScoringWeights(
        alpha=settings.alpha,
        beta=settings.beta,
        gamma=settings.gamma,
        delta=settings.delta,
        kappa=settings.kappa,
        recency_decay=settings.recency_decay,
    )


def _search_result_to_dict(result: SearchResult) -> dict:
    """Serialize a :class:`SearchResult` into a JSON-friendly dict."""
    return {
        "id": result.memory.id,
        "content": result.memory.content,
        # Sent back as memory_update's expected_content_sha256 (issue #52).
        "content_sha256": content_sha256(result.memory.content),
        "type": result.memory.type,
        "tags": result.memory.tags if isinstance(result.memory.tags, list) else json.loads(result.memory.tags or "[]"),
        "importance": result.memory.importance,
        "tier": result.memory.tier,
        "score": round(result.score, 4),
        "semantic_score": round(result.semantic_score, 4),
        "recency_score": round(result.recency_score, 4),
        "frequency_score": round(result.frequency_score, 4),
        "importance_score": round(result.importance_score, 4),
        "lexical_score": round(result.lexical_score, 4),
        "project_dir": result.memory.project_dir,
        "source_session": result.memory.source_session,
        "created_at": result.memory.created_at,
        "updated_at": result.memory.updated_at,
        "last_accessed": result.memory.last_accessed,
        "access_count": result.memory.access_count,
    }


def _search_result_to_summary_dict(result: SearchResult) -> dict:
    """Compact serialization for two-pass retrieval workflows (issue #7).

    Omits full content — returns a ~200-char preview instead.
    Callers use memory_get(id) for full content of selected results.
    """
    tags = (
        result.memory.tags
        if isinstance(result.memory.tags, list)
        else json.loads(result.memory.tags or "[]")
    )
    content = result.memory.content or ""
    preview = content[:200] + "..." if len(content) > 200 else content
    return {
        "id": result.memory.id,
        "type": result.memory.type,
        "tags": tags,
        "importance": result.memory.importance,
        "tier": result.memory.tier,
        "score": round(result.score, 4),
        "preview": preview,
        "project_dir": result.memory.project_dir,
        "source_session": result.memory.source_session,
        "created_at": result.memory.created_at,
        "updated_at": result.memory.updated_at,
        "last_accessed": result.memory.last_accessed,
        "access_count": result.memory.access_count,
    }


def _record_to_list_dict(record: MemoryRecord) -> dict:
    """Serialize a :class:`MemoryRecord` for the dashboard list view (A1).

    Includes full ``content`` (the browse view caps rows via ``limit``, and
    seeing the text is the whole point of deciding what to prune). ``tags`` is
    normalised to a list the same way the search serializers do, defending
    against the consolidation double-encode (see :func:`_memory_why_dict`).
    """
    tags = (
        record.tags
        if isinstance(record.tags, list)
        else json.loads(record.tags or "[]")
    )
    return {
        "id": record.id,
        "content": record.content,
        "type": record.type,
        "tags": tags,
        "importance": record.importance,
        "tier": record.tier,
        "access_count": record.access_count,
        "last_accessed": record.last_accessed,
        "created_at": record.created_at,
        "source_session": record.source_session,
        "project_dir": record.project_dir,
    }


def _reconcile_side(record: MemoryRecord) -> dict:
    """Serialize one side of a reconciliation candidate for the dashboard.

    A ~200-char preview (not full content) plus the fields a human needs to
    judge which memory is stale: type, tier, importance, updated_at, access.
    """
    content = record.content or ""
    preview = content[:200] + "..." if len(content) > 200 else content
    return {
        "id": record.id,
        "preview": preview,
        "type": record.type,
        "tier": record.tier,
        "importance": record.importance,
        # created_at is the direction basis (immutable). updated_at is included
        # for context but is NOT the keep/supersede signal (aging rewrites it).
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "access_count": record.access_count,
        "project_dir": record.project_dir,
    }


def _memory_why_dict(record: MemoryRecord) -> dict:
    """Provenance + lineage view of a memory — the "why do I know this?" read.

    Deliberately **excludes** ``content``: this is a provenance surface, not a
    content read, so it never echoes (potentially sensitive) memory text into a
    response that might get logged. Returns only the audit/lineage fields —
    ``source_session``, ``created_at``, ``last_accessed``, ``access_count`` and
    the ``supersedes`` / ``consolidated_from`` graph.

    ``consolidated_from`` is normalised to a ``list`` the same way ``tags`` is
    in :func:`_search_result_to_dict`: consolidation-written rows store this
    column double-encoded (``run_consolidation`` json-dumps the id list and
    ``insert_memory`` dumps it again), so after one decode in ``_row_to_record``
    it round-trips as a JSON *string*. Without this guard the lineage field —
    the whole point of ``memory_why`` — would be a string that consumers iterate
    character-by-character.
    """
    consolidated_from = (
        record.consolidated_from
        if isinstance(record.consolidated_from, list)
        else json.loads(record.consolidated_from or "[]")
    )
    return {
        "id": record.id,
        "source_session": record.source_session,
        "created_at": record.created_at,
        "last_accessed": record.last_accessed,
        "access_count": record.access_count,
        "supersedes": record.supersedes,
        "consolidated_from": consolidated_from,
    }


# ---------------------------------------------------------------------------
# Tool functions
# ---------------------------------------------------------------------------


async def tool_memory_store(
    content: str,
    type: str,
    tags: list[str] | None = None,
    importance: float = 5.0,
    project_dir: str | None = None,
    source_session: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Store a new memory with dedup detection.

    Parameters
    ----------
    content:
        The memory content to store.
    type:
        Memory type -- one of ``user``, ``feedback``, ``project``,
        ``reference``, ``lesson``.
    tags:
        Optional categorization tags.
    importance:
        Importance score (0.0--10.0, default 5.0).
    project_dir:
        Optional project directory scope.
    source_session:
        Optional session identifier.
    metadata:
        Optional arbitrary metadata dict.
    """
    _refuse_too_long(content, "content")
    conn, encoder, settings = _get_deps()
    try:
        result: DedupResult = store_with_dedup(
            conn=conn,
            encoder=encoder,
            content=content,
            type=type,
            tags=tags,
            importance=importance,
            project_dir=project_dir,
            source_session=source_session,
            metadata=metadata,
            dedup_threshold=settings.dedup_threshold,
            merge_max_chars=settings.merge_max_chars,
        )
        conn.commit()
        return {
            "action": result.action,
            "memory_id": result.memory_id,
            "merged_with": result.merged_with,
            "superseded": result.superseded,
        }
    finally:
        conn.close()


async def tool_memory_search(
    query: str,
    project_dir: str | None = None,
    top_k: int | None = None,
    token_budget: int | None = None,
    summary_only: bool = False,
    tags: list[str] | None = None,
    enforce_project_scope: bool = True,
    record_access: bool = True,
) -> dict:
    """Search memories using hybrid multi-signal retrieval.

    Combines semantic (vector) + lexical (FTS5 + keyword-overlap boost) +
    recency + frequency + importance signals. When ``MEMORY_KAPPA > 0``
    (default 0.30) memories matching the query's keywords get boosted
    above paraphrase-adjacent neighbours.

    Parameters
    ----------
    query:
        Natural-language search query. Also drives the keyword-overlap boost.
    project_dir:
        Optional project directory to scope results.
    top_k:
        Maximum number of results before the token-budget cut.
    token_budget:
        Optional cap on cumulative token cost of returned ``content``. Useful
        for fitting recall output into a hook-injected context block.
        Top-1 result is always returned even if it alone exceeds the budget.
    summary_only:
        When True, returns compact results (id, type, tags, importance, tier,
        score, 200-char preview, project_dir, source_session, timestamps,
        access_count) without the full ``content`` field.  Use for two-pass
        retrieval: first call with summary_only=True to find relevant IDs
        cheaply, then fetch full content with memory_get for selected results.
    tags:
        Optional list of tags that ALL returned memories must possess. Strict
        AND filter applied before ranking (so token_budget respects it).
    enforce_project_scope:
        When ``True`` (default) and ``project_dir`` is provided, memories owned
        by another explicit ``project_dir`` are excluded. For legacy unscoped
        records, a ``project:<other>`` tag is excluded unless the record carries
        ``scope:cross-project``.
    record_access:
        ``True`` (default) counts every returned memory as used: its
        ``access_count`` goes up and ``last_accessed`` becomes now, which
        raises its rank and keeps it from ageing. Pass ``False`` for a read
        nobody chose to make, such as a hook that lists memories at every
        session start (issue #61).
    """
    _refuse_too_long(query, "query")
    conn, encoder, settings = _get_deps()
    try:
        effective_top_k: int = top_k if top_k is not None else settings.top_k
        weights: ScoringWeights = favour_match(
            _weights_from_settings(settings), settings.search_prior_scale,
        )

        results: list[SearchResult] = search_memories(
            conn=conn,
            encoder=encoder,
            query=query,
            project_dir=project_dir,
            weights=weights,
            top_k=effective_top_k,
            token_budget=token_budget,
            tags=tags,
            enforce_project_scope=enforce_project_scope,
            update_access_on_retrieve=record_access,
        )
        conn.commit()
        serializer = _search_result_to_summary_dict if summary_only else _search_result_to_dict
        return {
            "results": [serializer(r) for r in results],
        }
    finally:
        conn.close()


async def tool_memory_recall(
    project_dir: str | None = None,
    initial_context: str = "",
    top_k: int | None = None,
    token_budget: int | None = None,
    record_access: bool = True,
) -> dict:
    """Session-start recall of relevant memories.

    Loads high-importance always-load memories unconditionally, plus
    semantically-and-lexically relevant memories if *initial_context* is
    provided.  When ``MEMORY_KAPPA > 0`` (default 0.30) memories that
    literally mention the initial_context's keywords rank higher than
    paraphrase-adjacent neighbours.

    Parameters
    ----------
    project_dir:
        Optional project directory to scope results. Explicit ownership is
        enforced while legacy tag-only memories retain broad recall behavior.
    initial_context:
        Free-text context for semantic+lexical bootstrapping. An empty
        string skips the optional ranked search but still loads always-load.
    top_k:
        Maximum number of results before the token-budget cut.
    token_budget:
        Optional cap on cumulative token cost of returned ``content``.
        Recommended default for session-start hook injection: 1500.
        Top-1 result is always returned even if it alone exceeds the budget.
    record_access:
        ``True`` (default) counts every returned memory as used: its
        ``access_count`` goes up and ``last_accessed`` becomes now, which
        raises its rank and keeps it from ageing. Pass ``False`` for a read
        nobody chose to make, such as a hook that lists memories at every
        session start (issue #61).
    """
    _refuse_too_long(initial_context, "initial_context")
    conn, encoder, settings = _get_deps()
    try:
        effective_top_k: int = top_k if top_k is not None else settings.top_k
        weights: ScoringWeights = _weights_from_settings(settings)

        results: list[SearchResult] = recall_session_memories(
            conn=conn,
            encoder=encoder,
            project_dir=project_dir,
            initial_context=initial_context,
            weights=weights,
            top_k=effective_top_k,
            token_budget=token_budget,
            update_access_on_retrieve=record_access,
        )
        conn.commit()
        return {
            "results": [_search_result_to_dict(r) for r in results],
        }
    finally:
        conn.close()


async def tool_memory_update(
    memory_id: str,
    content: str | None = None,
    importance: float | None = None,
    tags: list[str] | None = None,
    type: str | None = None,
    project_dir: str | None = None,
    expected_content_sha256: str | None = None,
) -> dict:
    """Update an existing memory.

    Only the provided fields are modified; all others remain unchanged.
    If *content* is updated, the embedding is also re-computed.

    Returns ``{"updated": True, "memory_id": ...}`` on success, plus
    ``"condition_checked": True`` when *expected_content_sha256* was given and
    held. That key is how a caller tells the condition was honoured: a server
    that predates it would have ignored the field, and its answer lacks the key.

    Parameters
    ----------
    memory_id:
        The ID of the memory to update.
    content:
        New content text (triggers re-embedding).
    importance:
        New importance score (0.0--10.0).
    tags:
        New tag list (replaces existing tags).
    type:
        New memory type.
    project_dir:
        Move the memory to this project scope, e.g. from a git worktree's path
        to the repository's main checkout (issue #38). It must be non-blank:
        widening a project memory to global is a visibility change this tool
        refuses to make. A move to a different canonical scope appends the old
        scope to ``metadata["previous_project_dirs"]``, so it can be audited
        and reversed.
    expected_content_sha256:
        Write only if the memory's content is still the content the caller
        read: the lower-case hex SHA-256 of that content's UTF-8 bytes (the
        read paths return it as ``content_sha256``). Without it, two callers
        that read the same memory and write it back erase each other's edit
        silently (issue #52). When the content has changed the write is
        refused with ``updated: False`` and ``conflict: True``; re-read the
        memory and apply the edit again. It guards the content only, whichever
        fields the update sets.
    """
    if content is not None:
        _refuse_too_long(content, "content")
    expected_hash: str | None = None
    if expected_content_sha256 is not None:
        expected_hash = expected_content_sha256.strip().lower()
        if not _SHA256_HEX.fullmatch(expected_hash):
            return {
                "updated": False,
                "memory_id": memory_id,
                "error": "expected_content_sha256 must be 64 hexadecimal characters",
            }

    conn, encoder, settings = _get_deps()
    try:
        # Verify the memory exists.
        existing: MemoryRecord | None = get_memory(conn, memory_id)
        if existing is None:
            return {"updated": False, "memory_id": memory_id, "error": "Memory not found"}
        if expected_hash is not None and content_sha256(existing.content) != expected_hash:
            return _content_conflict(memory_id)

        # Collect fields to update.
        fields: dict = {}
        if content is not None:
            fields["content"] = content
        if importance is not None:
            fields["importance"] = importance
        if tags is not None:
            fields["tags"] = tags
        if type is not None:
            fields["type"] = type
        if project_dir is not None:
            if not project_dir.strip():
                return {
                    "updated": False,
                    "memory_id": memory_id,
                    "error": "project_dir must be a non-blank path; memory_update never makes a memory global",
                }
            fields["project_dir"] = project_dir
            if not is_exact_scope_match(existing.project_dir, project_dir):
                history = existing.metadata.get("previous_project_dirs")
                fields["metadata"] = {
                    **existing.metadata,
                    "previous_project_dirs": [
                        *(history if isinstance(history, list) else []),
                        existing.project_dir,
                    ],
                }

        if not fields:
            return {"updated": False, "memory_id": memory_id, "error": "No fields to update"}

        # Encode BEFORE the first write: the UPDATE opens the write transaction,
        # so encoding after it held SQLite's write lock for the whole encode.
        # It also means the conditional UPDATE below decides on the content as
        # it is when the write happens, not as it was before a slow encode.
        new_embedding: list[float] | None = (
            encoder.encode(content) if content is not None else None
        )
        new_pieces: list[list[float]] = (
            encoder.encode_pieces(content) if content is not None else []
        )

        changed: int = update_memory(
            conn,
            memory_id,
            # The stored text whose hash the caller confirmed above. If another
            # writer changed it since, the UPDATE matches no row.
            expected_content=existing.content if expected_hash is not None else None,
            **fields,
        )
        if changed == 0:
            conn.rollback()
            if expected_hash is not None:
                return _content_conflict(memory_id)
            return {"updated": False, "memory_id": memory_id, "error": "Memory not found"}

        if new_embedding is not None:
            replace_vector(conn, memory_id, new_embedding)
            replace_pieces(conn, memory_id, new_pieces)

        conn.commit()
        result: dict = {"updated": True, "memory_id": memory_id}
        if expected_hash is not None:
            result["condition_checked"] = True
        return result
    finally:
        conn.close()


_SHA256_HEX: re.Pattern[str] = re.compile(r"[0-9a-f]{64}")


def _content_conflict(memory_id: str) -> dict:
    """The refusal ``tool_memory_update`` returns when the condition fails."""
    return {
        "updated": False,
        "memory_id": memory_id,
        "conflict": True,
        "error": (
            "The memory's content has changed since you read it, so this update "
            "was not written. Read the memory again and apply your edit to the "
            "current content."
        ),
    }


async def tool_memory_forget(
    memory_id: str,
    archive: bool = True,
) -> dict:
    """Archive or permanently delete a memory.

    Parameters
    ----------
    memory_id:
        The ID of the memory to forget.
    archive:
        If ``True`` (default), the memory is moved to the ``archived``
        tier and remains in the database.  If ``False``, the memory is
        permanently deleted.
    """
    conn, _, settings = _get_deps()
    try:
        existing: MemoryRecord | None = get_memory(conn, memory_id)
        if existing is None:
            return {"action": "not_found", "memory_id": memory_id, "error": "Memory not found"}

        if archive:
            update_memory(conn, memory_id, tier="archived")
            action = "archived"
        else:
            delete_memory(conn, memory_id)
            action = "deleted"

        conn.commit()
        return {"action": action, "memory_id": memory_id}
    finally:
        conn.close()


async def tool_memory_consolidate() -> dict:
    """Trigger manual consolidation of cold-tier memories.

    Clusters semantically similar cold memories, generates summaries,
    and archives the originals.
    """
    conn, encoder, settings = _get_deps()
    try:
        report: ConsolidationReport = run_consolidation(
            conn=conn,
            encoder=encoder,
        )
        conn.commit()
        return asdict(report)
    finally:
        conn.close()


async def tool_reconciliation_candidates(
    similarity_threshold: float = 0.85,
    limit: int = 100,
) -> dict:
    """Return contradiction-reconciliation candidates (A3) — read-only.

    Surfaces high-similarity, diverging pairs for HUMAN review. Nothing is
    superseded here; the human confirms via ``tool_reconciliation_apply``. Each
    candidate carries the ``newer`` (kept) and ``older`` (would-be-superseded)
    sides with previews so the reviewer can judge.
    """
    conn, _, _ = _get_deps()
    try:
        candidates = find_reconciliation_candidates(
            conn, similarity_threshold=similarity_threshold, limit=limit
        )
        results: list[dict] = []
        for c in candidates:
            newer = get_memory(conn, c.newer_id)
            older = get_memory(conn, c.older_id)
            if newer is None or older is None:
                continue
            results.append(
                {
                    "similarity": c.similarity,
                    "newer": _reconcile_side(newer),
                    "older": _reconcile_side(older),
                }
            )
        return {"candidates": results, "count": len(results)}
    finally:
        conn.close()


async def tool_reconciliation_apply(newer_id: str, older_id: str) -> dict:
    """Apply a HUMAN-CONFIRMED reconciliation: newer supersedes older, older archived.

    Mutating; must be called only after an explicit confirm. Never hard-deletes.
    Raises ``ReconciliationError`` (mapped to HTTP 400 by the route) on an
    invalid request (unknown id, pinned, already-archived, inverted direction).
    """
    conn, _, _ = _get_deps()
    try:
        result = apply_reconciliation(conn, newer_id, older_id)
        conn.commit()
        return result
    finally:
        conn.close()


async def tool_memory_stats() -> dict:
    """Return database statistics.

    Returns counts grouped by memory type and tier, the total, and the Tier A
    audit headline signals: ``never_retrieved`` (access_count = 0), ``unscoped``
    (project_dir IS NULL), and ``top_n_share`` (retrieval concentration).
    """
    conn, _, settings = _get_deps()
    try:
        return get_stats(conn)
    finally:
        conn.close()


async def tool_memory_why(memory_id: str) -> dict:
    """Explain why a memory is known — return its provenance and lineage.

    A thin, read-only inspection of a single memory: returns ``source_session``,
    ``created_at``, ``last_accessed``, ``access_count`` and the
    ``supersedes`` / ``consolidated_from`` lineage graph. Does **not** return
    ``content`` and does **not** bump ``access_count`` — inspecting a memory
    must not count as retrieving it, or it would pollute the very
    retrieval-frequency signal this surface exists to expose.

    Parameters
    ----------
    memory_id:
        The ID of the memory to explain.

    Returns
    -------
    dict
        ``{"found": True, ...lineage...}`` when the memory exists, otherwise
        ``{"found": False, "id": memory_id, "error": "Memory not found"}``.
    """
    conn, _, _ = _get_deps()
    try:
        record: MemoryRecord | None = get_memory(conn, memory_id)
        if record is None:
            return {"found": False, "id": memory_id, "error": "Memory not found"}
        return {"found": True, **_memory_why_dict(record)}
    finally:
        conn.close()


async def tool_memory_list(
    sort: str = "created_at",
    order: str = "desc",
    filter: str | None = None,
    tier: str | None = None,
    type: str | None = None,
    limit: int = 50,
    offset: int = 0,
    include_archived: bool = False,
) -> dict:
    """Paginated browse of the corpus for the dashboard (A1) — read-only.

    REST-only (``GET /api/v1/memories``); intentionally **not** registered as an
    MCP tool, so the MCP tool contract is unchanged. ``sort`` / ``order`` /
    ``filter`` are whitelist-validated in :func:`list_memories`, which raises
    ``ValueError`` on anything unknown — the route maps that to HTTP 400.
    """
    conn, _, _ = _get_deps()
    try:
        records: list[MemoryRecord] = list_memories(
            conn,
            sort=sort,
            order=order,
            filter=filter,
            tier=tier,
            type=type,
            limit=limit,
            offset=offset,
            include_archived=include_archived,
        )
        return {
            "results": [_record_to_list_dict(r) for r in records],
            "count": len(records),
        }
    finally:
        conn.close()


async def tool_memory_get(memory_id: str) -> dict:
    """Fetch one memory in full by ID (A1) — read-only.

    REST-only (``GET /api/v1/memories/{id}``), the read counterpart to the
    existing by-id ``PATCH`` / ``DELETE`` / ``why`` routes. It exists so an
    inspection surface can show a single record's full text without paging the
    whole list endpoint to find it.

    Like :func:`tool_memory_why`, this deliberately does **not** bump
    ``access_count``. Looking at a memory is not the same as retrieving one, and
    counting it as a retrieval would corrupt the frequency signal that both the
    retrieval scorer and this very surface depend on.
    """
    conn, _, _ = _get_deps()
    try:
        record: MemoryRecord | None = get_memory(conn, memory_id)
        if record is None:
            return {"found": False, "id": memory_id, "error": "Memory not found"}
        # content_sha256 is what a caller sends back as expected_content_sha256
        # to make its PATCH conditional on this exact text (issue #52).
        return {
            "found": True,
            **_record_to_list_dict(record),
            "content_sha256": content_sha256(record.content),
        }
    finally:
        conn.close()


async def tool_memory_aging() -> dict:
    """Run an aging cycle (importance decay + tier updates).

    Applies daily importance decay to all non-archived memories that
    haven't been accessed recently, then re-evaluates tier placement
    for every non-archived memory.
    """
    conn, _, settings = _get_deps()
    try:
        report: AgingReport = run_aging_cycle(
            conn=conn,
            decay_rate=settings.decay_rate,
            hot_access_threshold=settings.hot_access_threshold,
            warm_days=settings.warm_days,
            cold_days=settings.cold_days,
            cold_importance_threshold=settings.cold_importance_threshold,
        )
        conn.commit()
        return asdict(report)
    finally:
        conn.close()
