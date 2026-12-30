"""High-level search orchestrator for the multi-signal retrieval engine.

Provides two entry points:

- :func:`search_memories` — ad-hoc query search combining vector, FTS, and
  always-load candidates through multi-signal scoring.
- :func:`recall_session_memories` — session-start recall that loads user
  preferences, project context, and optionally performs a semantic search
  against an initial context string.
"""

from __future__ import annotations

import functools
import json
import re
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

from claude_memory.db.queries import (
    MemoryRecord,
    closest_distances,
    get_always_load,
    get_memory,
    search_fts,
    search_pieces,
    search_vec,
    update_access,
    word_rarity,
)
from claude_memory.embeddings.encoder import EmbeddingEncoder
from claude_memory.retrieval.reranker import (
    RetrievalCandidate,
    merge_candidates,
    rerank,
    tokenize,
)
from claude_memory.retrieval.scorer import ScoredCandidate, ScoringWeights
from claude_memory.scope import (
    canonicalize_project_dir,
    is_read_scope_compatible,
    is_recall_scope_compatible,
    project_dir_basename,
)


@dataclass(frozen=True, slots=True)
class SearchResult:
    """Final search result pairing a :class:`MemoryRecord` with its scores.

    Returned by :func:`search_memories` and :func:`recall_session_memories`.
    """

    memory: MemoryRecord
    score: float
    semantic_score: float
    recency_score: float
    frequency_score: float
    importance_score: float
    lexical_score: float = 0.0


# How much wider than *top_k* each candidate pool is drawn before scoring.
# Retrieval is a funnel: over-fetch from every backend, then let the
# multi-signal scorer pick the winners. This applies uniformly to the vector
# pool, the FTS pool, and (since issue #29) the always-load pool, so no single
# source can outnumber the others by orders of magnitude.
_CANDIDATE_POOL_MULTIPLIER: int = 3


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _vector_pool(
    conn: sqlite3.Connection,
    embedding: list[float],
    top_k: int,
    project_dir: str | None = None,
    recall_scope: bool = False,
    required_tags: list[str] | None = None,
) -> list[tuple[str, float]]:
    """The memories nearest to *embedding*, each by its closest part (issue #91).

    A memory's own vector covers its opening, its pieces all of it. Up to *top_k*
    memories come from each, so the pool never holds fewer than the opening alone
    would find. All of them are then measured by both: the closest part of a
    memory that its opening brought in may have just missed the other limit.
    """
    openings, pieces = (
        search(
            conn, embedding, top_k=top_k, project_dir=project_dir,
            recall_scope=recall_scope, required_tags=required_tags,
        )
        for search in (search_vec, search_pieces)
    )
    if not pieces:
        return openings
    found: dict[str, None] = dict.fromkeys(memory_id for memory_id, _ in openings + pieces)
    return list(closest_distances(conn, embedding, list(found)).items())


def _lookup_records(
    conn: sqlite3.Connection,
    memory_ids: list[str],
) -> dict[str, MemoryRecord]:
    """Batch-fetch :class:`MemoryRecord` objects by id.

    Returns a dict keyed by memory_id.  Missing ids are silently omitted
    (the memory may have been deleted between search and lookup).
    """
    records: dict[str, MemoryRecord] = {}
    for mid in memory_ids:
        record: MemoryRecord | None = get_memory(conn, mid)
        if record is not None:
            records[mid] = record
    return records


def _to_search_results(
    scored: list[ScoredCandidate],
    records: dict[str, MemoryRecord],
) -> list[SearchResult]:
    """Map :class:`ScoredCandidate` objects to :class:`SearchResult` objects.

    Candidates whose memory_id is not in *records* are dropped (race
    condition guard).
    """
    results: list[SearchResult] = []
    for sc in scored:
        record = records.get(sc.memory_id)
        if record is None:
            continue
        results.append(
            SearchResult(
                memory=record,
                score=sc.score,
                semantic_score=sc.semantic_score,
                recency_score=sc.recency_score,
                frequency_score=sc.frequency_score,
                importance_score=sc.importance_score,
                lexical_score=sc.lexical_score,
            )
        )
    return results


def _update_access_stats(
    conn: sqlite3.Connection,
    results: list[SearchResult],
) -> None:
    """Bump access count and last-accessed timestamp for returned memories."""
    for result in results:
        update_access(conn, result.memory.id)


# ---------------------------------------------------------------------------
# Tag filter (issue #8)
#
# Strict AND filter — only memories possessing ALL required_tags survive.
# Runs after record lookup but before reranker so that token_budget (issue #10)
# and top_k limits apply to the already-filtered set, not the full candidate pool.
# ---------------------------------------------------------------------------

def _parse_tags(raw: list[str] | str | None) -> list[str]:
    """Return a normalised tag list regardless of how tags are stored.

    MemoryRecord.tags may be a Python list (when constructed in tests or after
    a fresh query) or a JSON-encoded string (as SQLite stores it).
    """
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, ValueError):
        return []


def _apply_tag_filter(
    records: dict[str, MemoryRecord],
    required_tags: list[str] | None,
) -> dict[str, MemoryRecord]:
    """Return the subset of *records* where every required tag is present.

    When *required_tags* is ``None`` or empty, returns *records* unchanged.
    Tags on the record may be a Python list or a JSON-encoded string — both
    are handled via :func:`_parse_tags`.
    """
    if not required_tags:
        return records
    required = set(required_tags)  # set() deduplicates — ["a", "a"] behaves as ["a"]
    return {
        mid: record
        for mid, record in records.items()
        if required.issubset(set(_parse_tags(record.tags)))
    }


# ---------------------------------------------------------------------------
# Project scope enforcement (issue #9)
#
# An explicit MemoryRecord.project_dir is authoritative. Legacy records without
# one retain the project-tag behavior introduced for issue #9.
# ---------------------------------------------------------------------------


def _derive_project_id(project_dir: str | None) -> str | None:
    """Normalize a project directory path to a tag-compatible project identifier.

    Examples
    --------
    ``/projects/Example.App`` → ``example-app``
    ``/projects/Beta``       → ``beta``
    ``/projects/SideProject`` → ``sideproject``
    """
    if not project_dir:
        return None
    name = project_dir_basename(project_dir)
    if not name:
        return None
    # Lowercase; replace dots, underscores and spaces with hyphens; strip fringe hyphens.
    name = re.sub(r"[\s._]+", "-", name.lower()).strip("-")
    return name or None


def _apply_project_scope_filter(
    records: dict[str, MemoryRecord],
    project_dir: str | None,
) -> dict[str, MemoryRecord]:
    """Filter out memories that explicitly belong to a different project.

    A memory with an explicit ``project_dir`` is kept only when it matches the
    caller's canonical project directory. Tags cannot override that boundary.

    Legacy records without ``project_dir`` retain the original issue #9 tag
    behavior: no project tag is global, a matching project tag is kept, and
    ``scope:cross-project`` may override a conflicting project tag.
    When *project_dir* is ``None``, no filtering is applied.
    """
    if canonicalize_project_dir(project_dir) is None:
        return records

    project_id = _derive_project_id(project_dir)
    caller_tag = f"project:{project_id}" if project_id else None
    filtered: dict[str, MemoryRecord] = {}
    for mid, record in records.items():
        if record.project_dir:
            if is_read_scope_compatible(record.project_dir, project_dir):
                filtered[mid] = record
            continue

        if caller_tag is None:
            filtered[mid] = record  # no tag identity for root scopes; preserve legacy reads
            continue

        tags = set(_parse_tags(record.tags))
        project_tags = {t for t in tags if t.startswith("project:")}
        if not project_tags:
            filtered[mid] = record  # no explicit project claim → keep
            continue
        if caller_tag in project_tags:
            filtered[mid] = record  # matches caller → keep
            continue
        if "scope:cross-project" in tags:
            filtered[mid] = record  # explicitly cross-project → keep
            continue
        # Has project:<other> tag and no cross-project scope → exclude
    return filtered


# ---------------------------------------------------------------------------
# Token-budget truncation
#
# Callers (notably session-start-recall hooks) often have a tight context
# budget.  Rather than always returning ``top_k`` full memories, they can
# pass ``token_budget`` to cap the total content size of the returned list.
# ---------------------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def _get_tiktoken_encoding():
    """Return a cached tiktoken encoding, or ``None`` if tiktoken isn't installed.

    Uses ``cl100k_base`` as a reasonable approximation of Claude's BPE
    tokenizer; Anthropic's own tokenizer is proprietary but BPE-family, so
    tiktoken estimates are close enough for budgeting purposes (typically
    within 5-10%).
    """
    try:
        import tiktoken  # local import so tiktoken is an optional dependency
        return tiktoken.get_encoding("cl100k_base")
    except ImportError:
        return None


def _estimate_tokens(text: str) -> int:
    """Estimate the token count of *text*.

    Uses tiktoken's cl100k_base encoding when available, falling back to
    ``ceil(len(text) / 4)`` which tends to overestimate slightly for
    English prose — the safer direction when enforcing a budget.
    """
    if not text:
        return 0
    enc = _get_tiktoken_encoding()
    if enc is not None:
        return len(enc.encode(text))
    return (len(text) + 3) // 4


def _truncate_to_token_budget(
    results: list[SearchResult],
    token_budget: int,
) -> list[SearchResult]:
    """Keep results in rank order until the cumulative token cost exceeds the budget.

    Invariants
    ----------
    - Always includes the top-1 result, even if it alone exceeds the budget
      (the caller explicitly asked for results; returning zero would be
      worse than over-budget-by-one honesty).
    - Counts only ``memory.content`` (the dominant size contributor); scores
      and metadata are a rounding-error fraction of the payload.
    - A non-positive ``token_budget`` disables truncation (returns input).
    """
    if token_budget <= 0 or not results:
        return results
    kept: list[SearchResult] = []
    used: int = 0
    for i, r in enumerate(results):
        cost: int = _estimate_tokens(r.memory.content or "")
        if i == 0 or used + cost <= token_budget:
            kept.append(r)
            used += cost
        else:
            break
    return kept


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def search_memories(
    conn: sqlite3.Connection,
    encoder: EmbeddingEncoder,
    query: str,
    project_dir: str | None = None,
    weights: ScoringWeights = ScoringWeights(),
    top_k: int = 15,
    update_access_on_retrieve: bool = True,
    token_budget: int | None = None,
    tags: list[str] | None = None,
    enforce_project_scope: bool = True,
) -> list[SearchResult]:
    """Full multi-signal retrieval pipeline.

    Steps
    -----
    1. Embed the query text.
    2. Run vector search, FTS search, and always-load query.
    3. Merge and deduplicate candidates.
    4. Look up full :class:`MemoryRecord` for each candidate.
    5. Rerank with multi-signal scoring, tier-aware filtering, and keyword
       overlap (boost driven by ``weights.kappa``).
    6. Optionally truncate to a token budget.
    7. Optionally update access statistics for returned results.
    8. Return the final :class:`SearchResult` list.

    Parameters
    ----------
    conn:
        An open SQLite connection (with sqlite-vec and FTS5 loaded).
    encoder:
        The embedding encoder used to vectorise the query.
    query:
        Natural-language query string.  Also forwarded to :func:`rerank`
        so the keyword-overlap signal can use it.
    project_dir:
        If provided, scopes always-load and FTS results to this project
        directory.
    weights:
        Multi-signal scoring weights.  Set ``weights.kappa > 0`` to enable
        the keyword-overlap boost.
    top_k:
        Maximum number of results to return (before token-budget truncation).
    update_access_on_retrieve:
        When ``True``, bump access count and last-accessed timestamp for
        every returned memory.
    token_budget:
        Optional maximum cumulative token cost of the returned results'
        ``content``.  Results are iterated in ranking order and the list
        is truncated at the first candidate that would exceed the budget
        (top-1 is always included regardless).
    tags:
        Optional list of tags that ALL returned memories must possess (strict
        AND filter).  Applied after record lookup but before reranker, so
        token_budget and top_k limits apply to the already-filtered candidate
        set (resolves issue #10 ordering).
    enforce_project_scope:
        When ``True`` (default) and *project_dir* is provided, memories with a
        different explicit ``project_dir`` are excluded. For legacy unscoped
        records, a conflicting ``project:<other>`` tag is excluded unless it
        carries ``scope:cross-project``. Set to ``False`` for cross-project
        diagnostic queries.

    Returns
    -------
    list[SearchResult]
        Up to *top_k* results sorted by descending composite score, further
        truncated by *token_budget* if set.
    """
    # 1. Embed
    query_embedding: list[float] = encoder.encode(query)

    # 2. Search — SQLite is single-writer, so sequential is fine.
    #
    # A strict tags[] filter (step 4.5) only narrows the eventual result set.
    # Capping a pool before that filter runs can silently evict the only
    # candidate carrying a required tag — a false negative the caller has no
    # way to detect, since the response looks identical to "no matches
    # exist". The three sources close that gap differently:
    #   - search_vec takes required_tags directly and applies it as a true
    #     id-eligibility pre-filter inside its own SQL, as an exact
    #     case-sensitive json_each membership test equal to the strict
    #     filter (see search_vec's
    #     docstring), so its LIMIT is always safe to leave at the normal
    #     pool size — there is no global-then-filter step left to starve.
    #   - search_fts takes required_tags too. Its pool stays unbounded when
    #     tags are supplied, as it was before it could filter by them: only
    #     tagged memories are in it.
    #   - get_always_load has no SQL-level tag predicate, so when tags are
    #     supplied its pool goes genuinely unbounded (no LIMIT at all,
    #     `limit=None`, issue #29) instead of capped-then-filtered.
    pool_top_k: int = top_k * _CANDIDATE_POOL_MULTIPLIER
    unbounded_limit: int | None = None if tags else pool_top_k

    vec_results: list[tuple[str, float]] = _vector_pool(
        conn, query_embedding, top_k=pool_top_k,
        project_dir=project_dir, required_tags=tags,
    )
    fts_results: list[tuple[str, float]] = search_fts(
        conn, query, project_dir=project_dir, top_k=unbounded_limit, required_tags=tags,
    )
    always_load_ids: list[str] = get_always_load(
        conn, project_dir=project_dir, limit=unbounded_limit,
    )

    # 3. Merge
    candidates: list[RetrievalCandidate] = merge_candidates(
        vec_results, fts_results, always_load_ids,
    )

    # 4. Lookup
    all_ids: list[str] = [c.memory_id for c in candidates]
    records: dict[str, MemoryRecord] = _lookup_records(conn, all_ids)

    # 4.5 Strict tag filter (issue #8 — runs before reranker so token_budget
    #     and top_k apply to the filtered set, fixing issue #10 ordering).
    if tags:
        records = _apply_tag_filter(records, tags)
        candidates = [c for c in candidates if c.memory_id in records]

    # 4.6 Project scope enforcement (issues #9 and #21).
    if project_dir and enforce_project_scope:
        records = _apply_project_scope_filter(records, project_dir)
        candidates = [c for c in candidates if c.memory_id in records]

    # 4.7 A candidate that only the words or its importance brought in has no
    #     distance yet, and the scorer reads that as "nothing in common". Measure
    #     it, or a memory found by its exact words ranks below a vague one (#91).
    unmeasured: list[RetrievalCandidate] = [c for c in candidates if c.vec_distance is None]
    if unmeasured:
        distances: dict[str, float] = closest_distances(
            conn, query_embedding, [c.memory_id for c in unmeasured],
        )
        for candidate in unmeasured:
            candidate.vec_distance = distances.get(candidate.memory_id)

    # 5. Rerank — pass query so keyword-overlap signal can score candidates.
    scored: list[ScoredCandidate] = rerank(
        candidates, records, weights=weights, top_k=top_k, query=query,
        word_weights=word_rarity(conn, tokenize(query)),
    )

    # 6. Build results
    results: list[SearchResult] = _to_search_results(scored, records)

    # 7. Token-budget truncation (before access stats so we only mark what
    #    the caller actually receives)
    if token_budget is not None:
        results = _truncate_to_token_budget(results, token_budget)

    # 8. Update access stats
    if update_access_on_retrieve and results:
        _update_access_stats(conn, results)

    return results


def recall_session_memories(
    conn: sqlite3.Connection,
    encoder: EmbeddingEncoder,
    project_dir: str | None = None,
    initial_context: str = "",
    weights: ScoringWeights = ScoringWeights(),
    top_k: int = 20,
    token_budget: int | None = None,
    update_access_on_retrieve: bool = True,
) -> list[SearchResult]:
    """Session-start recall: load baseline context and relevant memories.

    Designed to be called once at the beginning of a conversation to prime
    the assistant with user preferences, project-specific settings, and
    semantically relevant memories.

    .. note::
        Explicit ``project_dir`` ownership is enforced during session recall.
        Legacy tag-only memories retain broad recall behavior so existing
        Claude sessions continue to receive global and cross-project context.

    Behaviour
    ---------
    - Always-load memories (user prefs, project config) are unconditionally
      included.
    - If *initial_context* is provided (e.g. the user's first message or a
      project summary), a semantic search is performed against it to surface
      additional relevant memories.
    - Results are deduplicated — a memory returned by both always-load and
      semantic search appears only once, with the higher score.

    Parameters
    ----------
    conn:
        An open SQLite connection.
    encoder:
        The embedding encoder.
    project_dir:
        Optional project directory to scope results.
    initial_context:
        Free-text context for semantic bootstrapping.  Pass an empty string
        to skip the semantic search and return only always-load memories.
    weights:
        Multi-signal scoring weights.
    top_k:
        Maximum total results to return (always-load memories count toward
        this limit).
    update_access_on_retrieve:
        When ``True``, every returned memory counts as used. A caller that
        lists memories nobody asked for passes ``False``: counting those reads
        ranked the listed rows higher, so they were listed again (issue #61).

    Returns
    -------
    list[SearchResult]
        Up to *top_k* results sorted by descending composite score.
    """
    # --- Always-load memories (unconditional) --------------------------------
    # Bounded to the same pool size as the vector and FTS candidate lists so a
    # mature corpus cannot turn "always load" into "load most of the database"
    # (issue #29).
    always_load_ids: list[str] = get_always_load(
        conn,
        project_dir=project_dir,
        limit=top_k * _CANDIDATE_POOL_MULTIPLIER,
    )

    # --- Semantic search (optional) ------------------------------------------
    semantic_candidates: list[RetrievalCandidate] = []
    if initial_context.strip():
        query_embedding: list[float] = encoder.encode(initial_context)

        vec_results: list[tuple[str, float]] = _vector_pool(
            conn, query_embedding, top_k=top_k * _CANDIDATE_POOL_MULTIPLIER,
            project_dir=project_dir, recall_scope=True,
        )
        fts_results: list[tuple[str, float]] = search_fts(
            conn,
            initial_context,
            project_dir=project_dir,
            top_k=top_k * _CANDIDATE_POOL_MULTIPLIER,
            recall_scope=True,
        )

        semantic_candidates = merge_candidates(vec_results, fts_results, [])

    # --- Merge both pools, deduplicating by id --------------------------------
    # Always-load membership travels on the ``is_always_load`` flag; it is not
    # a similarity claim. An earlier revision re-encoded the always-load set as
    # vector hits at a synthetic distance of 0.0, which handed every member the
    # full ``alpha`` weight regardless of relevance, and it forwarded only the
    # FTS half of the semantic pool, discarding candidates that vector search
    # alone had found. Between them that made the semantic signal binary and
    # left lexical overlap as the only query-sensitive term (issue #28).
    # Forward both real signals instead and let the scorer weigh them.
    all_candidates: list[RetrievalCandidate] = merge_candidates(
        vec_results=[
            (c.memory_id, c.vec_distance)
            for c in semantic_candidates
            if c.vec_distance is not None
        ],
        fts_results=[
            (c.memory_id, c.fts_rank)
            for c in semantic_candidates
            if c.fts_rank is not None
        ],
        always_load_ids=always_load_ids,
    )

    # --- Lookup, score, return ------------------------------------------------
    all_ids: list[str] = [c.memory_id for c in all_candidates]
    records: dict[str, MemoryRecord] = _lookup_records(conn, all_ids)

    # An explicit project_dir is an ownership boundary even for broad session
    # recall. Do not apply tag filtering here: Claude's legacy tag-only recall
    # behavior remains intentionally unchanged.
    records = {
        memory_id: record
        for memory_id, record in records.items()
        if is_recall_scope_compatible(record.project_dir, project_dir)
    }
    all_candidates = [
        candidate
        for candidate in all_candidates
        if candidate.memory_id in records
    ]

    # Pass initial_context as the "query" so keyword-overlap can boost
    # memories mentioning the user's stated focus.  When initial_context is
    # empty the boost naturally becomes a no-op.
    scored: list[ScoredCandidate] = rerank(
        all_candidates, records, weights=weights, top_k=top_k,
        query=initial_context if initial_context.strip() else None,
    )

    results: list[SearchResult] = _to_search_results(scored, records)

    # Apply token budget BEFORE bumping access stats so we don't inflate
    # access counts on memories the caller never actually receives.
    if token_budget is not None:
        results = _truncate_to_token_budget(results, token_budget)

    # Update access stats for recalled memories.
    if update_access_on_retrieve and results:
        _update_access_stats(conn, results)

    return results
