"""Candidate merging and multi-signal reranking.

This module sits between raw search results (vector, FTS5, always-load) and
the final ranked output.  It:

1. **Merges** candidates from three heterogeneous sources into a unified
   :class:`RetrievalCandidate` list, deduplicating by memory id.
2. **Reranks** candidates using the multi-signal scorer. A cold memory must
   also be a near-exact match to surface, and an archived one never does.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from claude_memory.retrieval.scorer import (
    ScoredCandidate,
    ScoringWeights,
    compute_combined_score,
)
from claude_memory.stop_words import STOP_WORDS

if TYPE_CHECKING:
    from claude_memory.db.queries import MemoryRecord


# ---------------------------------------------------------------------------
# Default tier thresholds — minimum semantic similarity required for a memory
# in each tier to be considered as a candidate.
# ---------------------------------------------------------------------------

# Warm has no bar (issue #81). It was 0.75, but real matches average 0.47 and a
# full-text match without a vector hit counts as 0, so a memory that went warm
# could no longer be found. Being old and little read already ranks it lower,
# through the recency and frequency signals.
_DEFAULT_TIER_THRESHOLDS: dict[str, float] = {
    "hot": 0.0,
    "warm": 0.0,
    "cold": 0.90,
}


@dataclass(slots=True)
class RetrievalCandidate:
    """A raw candidate from one or more search backends before scoring.

    Attributes
    ----------
    memory_id:
        The unique id of the memory.
    vec_distance:
        Cosine distance from vector search (lower = more similar).  ``None``
        when the candidate did not come from vector search.
    fts_rank:
        FTS5 rank score (lower = better match).  ``None`` when the candidate
        did not come from full-text search.
    is_always_load:
        ``True`` if this memory is flagged for unconditional loading (e.g.
        user preferences, project settings).
    """

    memory_id: str
    vec_distance: float | None = None
    fts_rank: float | None = None
    is_always_load: bool = False


# ---------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------

def merge_candidates(
    vec_results: list[tuple[str, float]],
    fts_results: list[tuple[str, float]],
    always_load_ids: list[str],
) -> list[RetrievalCandidate]:
    """Merge candidates from vector search, FTS5, and always-load lists.

    When a memory appears in multiple sources its signals are combined into a
    single :class:`RetrievalCandidate`.  Deduplication is by ``memory_id``.

    Parameters
    ----------
    vec_results:
        ``(memory_id, cosine_distance)`` pairs from the vector index.
    fts_results:
        ``(memory_id, fts_rank)`` pairs from the FTS5 index.
    always_load_ids:
        Memory ids that should always be loaded regardless of relevance.

    Returns
    -------
    list[RetrievalCandidate]
        A deduplicated candidate list ready for reranking.
    """
    candidates: dict[str, RetrievalCandidate] = {}

    for memory_id, distance in vec_results:
        candidate = candidates.setdefault(
            memory_id,
            RetrievalCandidate(memory_id=memory_id),
        )
        candidate.vec_distance = distance

    for memory_id, rank in fts_results:
        candidate = candidates.setdefault(
            memory_id,
            RetrievalCandidate(memory_id=memory_id),
        )
        candidate.fts_rank = rank

    for memory_id in always_load_ids:
        candidate = candidates.setdefault(
            memory_id,
            RetrievalCandidate(memory_id=memory_id),
        )
        candidate.is_always_load = True

    return list(candidates.values())


# ---------------------------------------------------------------------------
# Reranking
# ---------------------------------------------------------------------------

def _semantic_similarity_from_candidate(candidate: RetrievalCandidate) -> float:
    """Convert cosine distance to similarity, defaulting to 0.0 when absent.

    Cosine distance is ``1 - cosine_similarity``, so:
        ``similarity = 1.0 - distance``

    If the candidate has no vector distance (e.g. it came only from FTS or
    the always-load set), we return 0.0 and rely on other signals.
    """
    if candidate.vec_distance is not None:
        return max(0.0, min(1.0 - candidate.vec_distance, 1.0))
    return 0.0


def _days_since(dt: datetime | str | None) -> float:
    """Return the number of days between *dt* and now (UTC).

    Accepts a :class:`datetime`, an ISO-8601 string, or ``None``.
    Returns 0.0 if *dt* is ``None`` (treat as "just now").
    """
    if dt is None:
        return 0.0
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return 0.0
    now = datetime.now(timezone.utc)
    # Ensure the stored datetime is timezone-aware; assume UTC if naive.
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = now - dt
    return max(delta.total_seconds() / 86_400.0, 0.0)


# ---------------------------------------------------------------------------
# Keyword-overlap (hybrid-boost) support
#
# Semantic search alone can miss entity-specific recall — e.g. "What degree
# did I graduate with?" where the correct memory contains the exact string
# "Business Administration" but has a lower embedding similarity than a
# paraphrase-adjacent neighbour.  Adding a small lexical-overlap signal
# recovers these cases cheaply.  Weight is tunable via MEMORY_KAPPA
# (ScoringWeights.kappa); 0.30 is the production default (matches the
# point at which mempalace's LoCoMo R@10 jumps from 60% → 89%).
# ---------------------------------------------------------------------------

_TOKEN_PATTERN = re.compile(r"[^\W_]\w{2,}|[^\W_]?\d\w?")


def tokenize(text: str) -> set[str]:
    """Extract a set of lowercase keyword tokens from free text.

    Rules
    -----
    - Tokens are runs of letters, digits and underscores, without a leading
      underscore.
    - Minimum length 3 characters (e.g. ``"py"`` is dropped, ``"pyd"`` kept),
      or shorter with a digit in it: an issue number or ``v2`` is often the one
      word that says which memory is meant.
    - Lowercased; stopwords removed.
    - Underscores are preserved so snake_case identifiers survive as single
      tokens (``memory_store`` is one token, not two).

    Returns an empty set for ``None`` or empty input.
    """
    if not text:
        return set()
    tokens = _TOKEN_PATTERN.findall(text.lower())
    return {t for t in tokens if t not in STOP_WORDS}


def _keyword_overlap(
    query_tokens: set[str],
    record: MemoryRecord,
    word_weights: dict[str, float] | None = None,
) -> float:
    """Fraction of the query's meaningful tokens that appear in *record*.

    Computed over ``record.content`` plus ``record.tags``.  Returns a value
    in ``[0, 1]`` where 1.0 means every query keyword has a literal match.
    With *word_weights* a token counts for its weight; without, all count alike.

    Returns 0.0 if *query_tokens* is empty (equivalent to disabling the
    keyword boost for this candidate).
    """
    if not query_tokens:
        return 0.0
    content: str = getattr(record, "content", "") or ""
    tags = getattr(record, "tags", None)
    if isinstance(tags, list):
        tags_text: str = " ".join(str(t) for t in tags)
    elif isinstance(tags, str):
        tags_text = tags
    else:
        tags_text = ""
    record_tokens: set[str] = tokenize(f"{content} {tags_text}")
    if not record_tokens:
        return 0.0
    hits: set[str] = query_tokens & record_tokens
    if word_weights is None:
        return len(hits) / len(query_tokens)
    return sum(word_weights[t] for t in hits) / sum(word_weights[t] for t in query_tokens)


def rerank(
    candidates: list[RetrievalCandidate],
    memory_records: dict[str, MemoryRecord],
    weights: ScoringWeights = ScoringWeights(),
    top_k: int = 15,
    tier_thresholds: dict[str, float] | None = None,
    query: str | None = None,
    word_weights: dict[str, float] | None = None,
) -> list[ScoredCandidate]:
    """Score, filter, and rank retrieval candidates.

    Applies **tier-aware filtering**:

    - ``hot`` and ``warm``: no threshold — always considered.
    - ``cold``: semantic similarity must be at least 0.90.
    - ``archived``: never returned, not even with ``always_load``.
    - ``always_load``: bypasses all thresholds unconditionally.

    Thresholds are customisable via *tier_thresholds*.

    Parameters
    ----------
    candidates:
        Merged candidates from :func:`merge_candidates`.
    memory_records:
        A mapping of ``memory_id → MemoryRecord`` looked up from the
        database.  Candidates whose id is not present here are silently
        skipped (the memory may have been deleted between search and
        rerank).
    weights:
        Multi-signal scoring weights.
    top_k:
        Maximum number of results to return.
    tier_thresholds:
        Override the default minimum semantic-similarity thresholds per
        tier.  Keys are tier names (``"hot"``, ``"warm"``, ``"cold"``);
        values are floats in [0, 1].
    query:
        The query text, for the keyword-overlap signal.
    word_weights:
        A weight for every token of *query*, so that some count for more in
        that signal. ``None`` counts them alike.

    Returns
    -------
    list[ScoredCandidate]
        Up to *top_k* candidates sorted by descending composite score.
    """
    thresholds: dict[str, float] = (
        tier_thresholds if tier_thresholds is not None else _DEFAULT_TIER_THRESHOLDS
    )

    # Tokenise the query once up front; an empty set disables the keyword
    # boost for all candidates in this call (lexical_score=0.0).
    query_tokens: set[str] = tokenize(query) if query else set()

    scored: list[ScoredCandidate] = []

    for candidate in candidates:
        record = memory_records.get(candidate.memory_id)
        if record is None:
            # Memory was deleted after the search indices returned it.
            continue

        # Archived is the terminal "removed" tier — never retrievable, even if
        # flagged always-load. This is what makes an A3 reconciliation
        # (supersede + archive the older) actually stop the superseded memory
        # surfacing in search/recall; it also keeps consolidation's archived
        # originals out of results. Only get_always_load excluded archived
        # before, so vec/FTS candidates could still resurface it.
        if getattr(record, "tier", "hot") == "archived":
            continue

        semantic_sim: float = _semantic_similarity_from_candidate(candidate)

        # --- Tier-aware filtering -------------------------------------------
        if not candidate.is_always_load:
            tier: str = getattr(record, "tier", "hot")
            min_similarity: float = thresholds.get(tier, 0.0)
            if semantic_sim < min_similarity:
                continue

        # --- Score -----------------------------------------------------------
        days: float = _days_since(getattr(record, "last_accessed", None))
        access_count: int = getattr(record, "access_count", 0)
        importance: float = getattr(record, "importance", 5.0)
        lexical: float = _keyword_overlap(query_tokens, record, word_weights)

        sc = compute_combined_score(
            semantic_similarity=semantic_sim,
            days_since_access=days,
            access_count=access_count,
            importance=importance,
            weights=weights,
            memory_id=candidate.memory_id,
            lexical_score=lexical,
        )
        scored.append(sc)

    # Sort descending by composite score, then by semantic as tie-breaker.
    scored.sort(key=lambda s: (s.score, s.semantic_score), reverse=True)

    return scored[:top_k]
