"""In a search, the match with the query decides the order (issues #74 and #91).

Recency, frequency and importance say nothing about the query, but together they
could outweigh it: an unrelated memory of high importance ranked above the one
the query described. These tests cover the three changes to the ranking: the
weights ``memory_search`` uses, rare words counting for more, and a real
similarity for a memory that only its words or its importance brought in.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from claude_memory.config import MemorySettings
from claude_memory.db.queries import (
    closest_distances,
    insert_memory,
    replace_pieces,
    search_fts,
    search_vec,
    word_rarity,
)
from claude_memory.mcp import tools
from claude_memory.retrieval.reranker import _keyword_overlap
from claude_memory.retrieval.scorer import ScoringWeights, favour_match
from claude_memory.retrieval.search import _vector_pool, search_memories

from tests.test_tag_filter import _AxisEncoder, _make_record, _near, _real_vec_connection, _unit

PROJECT: str = "/projects/example"
FAR: list[float] = _unit(5)


@pytest.fixture()
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = _real_vec_connection(tmp_path / "vec.db")
    yield connection
    connection.close()


def _add(
    conn: sqlite3.Connection,
    id: str,
    content: str = "unrelated",
    embedding: list[float] = FAR,
    importance: float = 5.0,
    access_count: int = 0,
    tags: list[str] | None = None,
) -> None:
    record = _make_record(id, tags=tags or [])
    record.content = content
    record.importance = importance
    record.access_count = access_count
    record.project_dir = PROJECT
    insert_memory(conn, record, embedding)


def _ids(conn: sqlite3.Connection, query: str, **kwargs: Any) -> list[str]:
    found = search_memories(
        conn, _AxisEncoder(), query=query, project_dir=PROJECT, update_access_on_retrieve=False,  # type: ignore[arg-type]
        **kwargs,
    )
    return [r.memory.id for r in found]


# ── Weights ──────────────────────────────────────────────────────────────


class TestFavourMatch:
    WEIGHTS = ScoringWeights(alpha=0.45, beta=0.20, gamma=0.10, delta=0.25, kappa=0.30, recency_decay=0.002)

    @pytest.mark.parametrize("scale", [0.0, 0.2, 0.7, 1.0])
    def test_the_total_and_the_balance_within_each_group_stay(self, scale: float) -> None:
        w = favour_match(self.WEIGHTS, scale)
        assert w.alpha + w.beta + w.gamma + w.delta + w.kappa == pytest.approx(1.30)
        assert w.alpha / w.kappa == pytest.approx(0.45 / 0.30)
        assert (w.beta, w.gamma, w.delta) == pytest.approx((0.20 * scale, 0.10 * scale, 0.25 * scale))
        assert w.recency_decay == 0.002

    def test_one_changes_nothing(self) -> None:
        assert favour_match(self.WEIGHTS, 1.0) == self.WEIGHTS

    def test_with_the_keyword_signal_off_meaning_takes_it_all(self) -> None:
        w = favour_match(ScoringWeights(), 0.0)
        assert (w.alpha, w.kappa) == pytest.approx((1.0, 0.0))

    def test_without_any_match_weight_there_is_nothing_to_favour(self) -> None:
        by_importance = ScoringWeights(alpha=0.0, beta=0.0, gamma=0.0, delta=1.0, kappa=0.0)
        assert favour_match(by_importance, 0.0) == by_importance

    @pytest.mark.parametrize("scale", [-0.1, 1.1])
    def test_the_setting_is_a_share(self, scale: float) -> None:
        with pytest.raises(ValidationError):
            MemorySettings(search_prior_scale=scale)


@pytest.mark.parametrize(
    ("scale", "first"), [(None, "described"), ("1.0", "important")], ids=["default", "as-before"],
)
async def test_the_search_tool_puts_the_match_first(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scale: str | None, first: str,
) -> None:
    _add(conn, "described", "grease the crane", _near(9, 0.9), importance=3.0)
    _add(conn, "important", "something else", _near(9, 2.5), importance=10.0, access_count=1000)
    conn.commit()  # the tool opens a connection of its own
    if scale is not None:
        monkeypatch.setenv("MEMORY_SEARCH_PRIOR_SCALE", scale)
    monkeypatch.setattr(
        tools, "_get_deps", lambda: (_real_vec_connection(tmp_path / "vec.db"), _AxisEncoder(), MemorySettings()),
    )

    found = await tools.tool_memory_search(query="crane maintenance before winter storms", project_dir=PROJECT)

    assert found["results"][0]["id"] == first


# ── Words ────────────────────────────────────────────────────────────────


class TestRareWords:
    @pytest.fixture()
    def corpus(self, conn: sqlite3.Connection) -> sqlite3.Connection:
        for i in range(20):
            _add(conn, f"common-{i}", f"the harbour project, entry number{i}")
        _add(conn, "code", "error ts2339 came back")
        return conn

    def test_a_word_in_fewer_memories_weighs_more(self, corpus: sqlite3.Connection) -> None:
        rarity = word_rarity(corpus, {"harbour", "ts2339", "absent_word"})
        assert 0 < rarity["harbour"] < rarity["ts2339"] < rarity["absent_word"]

    def test_no_words_no_weights(self, corpus: sqlite3.Connection) -> None:
        assert word_rarity(corpus, set()) == {}

    def test_a_memory_found_just_before_the_last_one_was_deleted_can_be_scored(
        self, conn: sqlite3.Connection,
    ) -> None:
        record = _make_record("m", tags=[])
        record.content = "the crane"
        assert _keyword_overlap({"crane"}, record, word_rarity(conn, {"crane"})) == 1.0

    def test_one_rare_word_beats_two_common_ones(self, corpus: sqlite3.Connection) -> None:
        assert _ids(corpus, "harbour project ts2339", weights=ScoringWeights(kappa=1.0))[0] == "code"

    def test_a_number_finds_the_memory_that_has_it(self, conn: sqlite3.Connection) -> None:
        _add(conn, "ticket", "ticket 42 is about the crane", importance=3.0)
        _add(conn, "important", "something else", importance=6.0)
        assert _ids(conn, "42", top_k=1, weights=ScoringWeights(kappa=0.3)) == ["ticket"]

    def test_the_overlap_stays_between_none_and_all(self) -> None:
        record = _make_record("m", tags=[])
        record.content = "error ts2339"
        weights = {"error": 1.0, "ts2339": 3.0, "harbour": 4.0}
        assert _keyword_overlap({"error", "ts2339"}, record, weights) == 1.0
        assert _keyword_overlap({"error", "ts2339", "harbour"}, record, weights) == 0.5
        assert _keyword_overlap({"harbour"}, record, weights) == 0.0
        assert _keyword_overlap(set(), record, {}) == 0.0


# ── A real similarity for every candidate ────────────────────────────────


class TestEveryCandidateIsMeasured:
    def test_the_closest_part_counts(self, conn: sqlite3.Connection) -> None:
        _add(conn, "opening", embedding=_unit(0))
        replace_pieces(conn, "opening", [_unit(3), _unit(4)])
        _add(conn, "end", embedding=FAR)
        replace_pieces(conn, "end", [_unit(3), _unit(0)])
        _add(conn, "short", embedding=_near(9, 1.0))

        distances = closest_distances(conn, _unit(0), ["opening", "end", "short", "no-such-id"])

        assert distances == pytest.approx({"opening": 0.0, "end": 0.0, "short": 1 - 0.5 ** 0.5}, abs=1e-5)
        assert closest_distances(conn, _unit(0), []) == {}

    @pytest.mark.parametrize("session_start", [False, True], ids=["search", "recall"])
    def test_a_closer_piece_that_just_missed_the_limit_counts(
        self, conn: sqlite3.Connection, session_start: bool,
    ) -> None:
        # The opening alone brings "target" in: other memories' pieces are nearer than its own.
        _add(conn, "target", embedding=_near(9, 0.6))
        replace_pieces(conn, "target", [_near(9, 0.5)])
        for i in range(5):
            _add(conn, f"other-{i}")
            replace_pieces(conn, f"other-{i}", [_near(9, 0.1)])

        pool = dict(_vector_pool(conn, _unit(0), top_k=2, project_dir=PROJECT, recall_scope=session_start))

        assert pool["target"] == pytest.approx(closest_distances(conn, _unit(0), ["target"])["target"])
        assert pool["target"] < dict(search_vec(conn, _unit(0), top_k=1))["target"]

    @pytest.mark.parametrize(
        ("content", "importance"), [("the crane", 5.0), ("unrelated", 9.0)], ids=["by-its-words", "by-importance"],
    )
    def test_one_outside_the_vector_pool_still_gets_its_similarity(
        self, conn: sqlite3.Connection, content: str, importance: float,
    ) -> None:
        for i in range(8):  # top_k=2 draws six from the vector search
            _add(conn, f"near-{i}", embedding=_near(9, 0.1 * i))
        _add(conn, "outside", content, _near(9, 1.0), importance=importance)

        found = search_memories(
            conn, _AxisEncoder(), query="crane", project_dir=PROJECT, top_k=2,  # type: ignore[arg-type]
            weights=ScoringWeights(alpha=0.1, delta=1.0, kappa=1.0), update_access_on_retrieve=False,
        )

        by_id = {r.memory.id: r for r in found}
        assert by_id["outside"].semantic_score == pytest.approx(0.5 ** 0.5, abs=1e-5)


@pytest.mark.parametrize("scope", [{}, {"project_dir": PROJECT}, {"project_dir": PROJECT, "recall_scope": True}])
def test_full_text_search_filters_by_tags_before_its_limit(conn: sqlite3.Connection, scope: dict) -> None:
    for i in range(5):
        _add(conn, f"untagged-{i}", "crane crane crane")
    _add(conn, "one-tag", "crane crane", tags=["a"])
    _add(conn, "both-tags", "a crane among many other words", tags=["a", 'b"%'])
    assert [id for id, _ in search_fts(conn, "crane", top_k=1, required_tags=["a", 'b"%'], **scope)] == ["both-tags"]
