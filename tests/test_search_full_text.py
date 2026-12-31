"""Search reads the whole of a long memory, not only its opening (issue #91).

The embedding model stops after 256 tokens without saying so, so a memory had a
vector of its first paragraph or two. These tests cover the vectors of its
pieces: cutting the text, storing them with every write, finding a memory by any
of them, and filling them in for a database that has none.

The database tests run the real sqlite-vec: the conditions they check sit inside
its nearest-neighbour query and in triggers on its tables.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import threading
from collections.abc import Iterator
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_memory import server
from claude_memory.config import MemorySettings
from claude_memory.db.queries import (
    delete_memory,
    get_memory,
    insert_memory,
    memories_to_index,
    replace_pieces,
    replace_vector,
    search_fts,
    search_pieces,
    search_vec,
    update_memory,
)
from claude_memory.embeddings import encoder as encoder_module
from claude_memory.embeddings.encoder import EmbeddingEncoder
from claude_memory.lifecycle.dedup import DedupResult, store_with_dedup
from claude_memory.lifecycle.indexing import index_waiting_memories
from claude_memory.mcp import tools
from claude_memory.retrieval.search import recall_session_memories, search_memories

from tests.test_tag_filter import _make_record, _near, _real_vec_connection, _unit

PROJECT: str = "/projects/example"
FAR: list[float] = _unit(5)  # at a right angle to the query, which is axis 0


def _off(amount: float) -> list[float]:
    """A vector that is farther from the query the larger *amount* is."""
    return _near(9, amount)


class TopicEncoder:
    """One vector per topic word; a text is encoded by its first line only.

    That is the real model's behaviour in miniature: ``encode`` misses whatever
    comes later, and ``encode_pieces`` has one vector for every line.
    """

    topics: dict[str, list[float]] = {"apples": _unit(0), "boats": _unit(1), "clocks": _unit(2)}

    def encode(self, text: str) -> list[float]:
        first_line: str = text.splitlines()[0]
        return next((v for topic, v in self.topics.items() if topic in first_line), FAR)

    def encode_pieces(self, text: str) -> list[list[float]]:
        lines: list[str] = [line for line in text.splitlines() if line.strip()]
        return [self.encode(line) for line in lines] if len(lines) > 1 else []


@pytest.fixture()
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = _real_vec_connection(tmp_path / "vec.db")
    yield connection
    connection.close()


def _add(
    conn: sqlite3.Connection,
    id: str,
    pieces: list[list[float]] | None = None,
    content: str = "unrelated",
    tier: str = "hot",
    tags: list[str] | None = None,
    project_dir: str | None = PROJECT,
) -> None:
    record = _make_record(id, tags=tags or [])
    record.content = content
    record.tier = tier
    record.importance = 5.0  # below the always-load bar, which has its own pool
    record.project_dir = project_dir
    insert_memory(conn, record, FAR)
    if pieces is not None:
        replace_pieces(conn, id, pieces)


def _stored(conn: sqlite3.Connection) -> tuple[int, int]:
    """How many pieces are stored, and how many memories count as done."""
    return tuple(  # type: ignore[return-value]
        conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
        for table in ("memory_pieces", "memories_indexed")
    )


# ── Finding a memory by any part of it ───────────────────────────────────


@pytest.mark.parametrize("session_start", [False, True], ids=["search", "recall"])
def test_a_memory_is_found_by_what_its_end_says(conn: sqlite3.Connection, session_start: bool) -> None:
    encoder = TopicEncoder()
    for i in range(12):  # closer to the query than the target's opening is
        _add(conn, f"filler-{i}", content=f"filler{i}")
        conn.execute("UPDATE memories_vec SET embedding = ? WHERE id = ?", (str(_off(2.0)), f"filler-{i}"))
    store_with_dedup(
        conn, encoder, content="notes on clocks\nmore on that\nfinally apples", type="lesson",  # type: ignore[arg-type]
        tags=[], project_dir=PROJECT, importance=5.0,
    )

    if session_start:
        found = recall_session_memories(
            conn, encoder, project_dir=PROJECT, initial_context="apples", top_k=1,  # type: ignore[arg-type]
            update_access_on_retrieve=False,
        )
    else:
        found = search_memories(
            conn, encoder, query="apples", project_dir=PROJECT, top_k=1, update_access_on_retrieve=False,  # type: ignore[arg-type]
        )
    assert [r.memory.content.splitlines()[-1] for r in found] == ["finally apples"]
    assert found[0].semantic_score == pytest.approx(1.0)


class TestSearchPieces:
    def test_each_memory_counts_once_with_its_closest_piece(self, conn: sqlite3.Connection) -> None:
        # 40 pieces of one memory are nearer than anything another memory has.
        _add(conn, "long", [_off(0.001 * i) for i in range(40)])
        _add(conn, "second", [_unit(3), _off(0.5)])
        _add(conn, "third", [_off(0.9), _unit(4)])

        found = search_pieces(conn, _unit(0), top_k=3)

        assert [id for id, _ in found] == ["long", "second", "third"]
        assert found[0][1] == pytest.approx(0.0, abs=1e-6)

    def test_no_more_than_asked_for(self, conn: sqlite3.Connection) -> None:
        for i in range(5):
            _add(conn, f"m{i}", [_off(0.1 * i)])
        assert [id for id, _ in search_pieces(conn, _unit(0), top_k=2)] == ["m0", "m1"]

    def test_nothing_stored_is_no_result(self, conn: sqlite3.Connection) -> None:
        _add(conn, "short", [])
        assert search_pieces(conn, _unit(0), top_k=5) == []

    def test_a_short_memory_beside_a_long_one_does_not_empty_the_result(self, conn: sqlite3.Connection) -> None:
        _add(conn, "short", [])
        _add(conn, "waiting", None)
        _add(conn, "long", [_unit(0)])
        assert [id for id, _ in search_pieces(conn, _unit(0), top_k=5)] == ["long"]

    @pytest.mark.parametrize(
        ("scope", "expected"),
        [
            ({}, {"mine", "global", "foreign"}),
            ({"project_dir": PROJECT}, {"mine", "global"}),
            ({"project_dir": PROJECT, "recall_scope": True}, {"mine", "global"}),
            ({"required_tags": ["wanted"]}, {"global"}),
        ],
        ids=["everything", "read-scope", "recall-scope", "tags"],
    )
    def test_only_memories_the_caller_may_get(
        self, conn: sqlite3.Connection, scope: dict, expected: set[str],
    ) -> None:
        _add(conn, "mine", [_off(0.3)])
        _add(conn, "global", [_off(0.4)], project_dir=None, tags=["wanted"])
        _add(conn, "foreign", [_off(0.1)], project_dir="/projects/other")
        for i in range(30):  # nearest of all, and never returned
            _add(conn, f"archived-{i}", [_off(0.001 * i)], tier="archived", tags=["wanted"])
        assert {id for id, _ in search_pieces(conn, _unit(0), top_k=3, **scope)} == expected


# ── Pieces follow the text ───────────────────────────────────────────────


class TestPiecesFollowTheText:
    def test_deleting_a_memory_removes_them(self, conn: sqlite3.Connection) -> None:
        _add(conn, "gone", [_unit(0), _unit(1)])
        _add(conn, "stays", [_unit(2)])
        delete_memory(conn, "gone")
        assert _stored(conn) == (1, 1)

    def test_a_writer_that_knows_nothing_of_pieces_leaves_none_behind(self, conn: sqlite3.Connection) -> None:
        _add(conn, "m", [_unit(0), _unit(1)])
        update_memory(conn, "m", content="another text")
        assert _stored(conn) == (0, 0)
        assert memories_to_index(conn, 10) == [("m", "another text")]

    def test_a_script_without_the_vector_extension_can_still_write(
        self, conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        for id in ("changed", "deleted", "stays"):
            _add(conn, id, [_unit(0), _unit(1)])
        conn.commit()

        plain = sqlite3.connect(tmp_path / "vec.db")
        plain.execute("UPDATE memories SET content = 'another text' WHERE id = 'changed'")
        plain.execute("DELETE FROM memories WHERE id = 'deleted'")
        plain.commit()
        plain.close()

        assert [id for id, _ in search_pieces(conn, _unit(0), top_k=5)] == ["stays"]
        assert _stored(conn) == (2, 1)

    def test_replacing_the_row_removes_them(self, conn: sqlite3.Connection) -> None:
        # INSERT OR REPLACE deletes the old row without running a DELETE trigger.
        _add(conn, "m", [_unit(0), _unit(1)])
        conn.execute(
            "INSERT OR REPLACE INTO memories (id, content, type, created_at, updated_at, last_accessed) "
            "SELECT id, 'another text', type, created_at, updated_at, last_accessed FROM memories",
        )
        assert _stored(conn) == (0, 0)
        assert memories_to_index(conn, 10) == [("m", "another text")]

    def test_another_memory_that_takes_the_id_gets_none_of_them(self, conn: sqlite3.Connection) -> None:
        _add(conn, "m", [_unit(0)])
        _add(conn, "other", [])
        conn.execute("UPDATE memories SET id = 'renamed' WHERE id = 'm'")
        conn.execute("UPDATE memories SET id = 'm' WHERE id = 'other'")
        assert search_pieces(conn, _unit(0), top_k=5) == []
        assert {id for id, _ in memories_to_index(conn, 5)} == {"m", "renamed"}

    def test_a_row_pushed_out_by_a_changed_id_leaves_none(self, conn: sqlite3.Connection) -> None:
        _add(conn, "taken", [_unit(0)])
        _add(conn, "other", [])
        conn.execute("UPDATE OR REPLACE memories SET id = 'taken' WHERE id = 'other'")
        assert _stored(conn) == (0, 0)
        assert [id for id, _ in memories_to_index(conn, 5)] == ["taken"]

    def test_other_changes_keep_them(self, conn: sqlite3.Connection) -> None:
        _add(conn, "m", [_unit(0), _unit(1)])
        update_memory(conn, "m", importance=9.0, tier="cold", content="unrelated")
        assert _stored(conn) == (2, 1)

    def test_storing_again_replaces_them(self, conn: sqlite3.Connection) -> None:
        _add(conn, "m", [_unit(0), _unit(1), _unit(2)])
        replace_pieces(conn, "m", [_unit(3)])
        assert _stored(conn) == (1, 1)
        assert [id for id, _ in search_pieces(conn, _unit(3), top_k=1)] == ["m"]

    def test_a_merge_stores_the_pieces_of_the_merged_text(self, conn: sqlite3.Connection) -> None:
        encoder = TopicEncoder()
        store = {"type": "lesson", "tags": [], "project_dir": PROJECT, "importance": 5.0}
        first = store_with_dedup(conn, encoder, content="about clocks", **store)  # type: ignore[arg-type]
        assert _stored(conn) == (0, 1)
        store_with_dedup(conn, encoder, content="clocks again\nand boats", **store)  # type: ignore[arg-type]

        merged = get_memory(conn, first.memory_id)
        assert merged is not None and "and boats" in merged.content
        assert [id for id, distance in search_pieces(conn, _unit(1), top_k=1) if distance < 0.01] == [first.memory_id]


class TestDeletedWhileItsNewTextWasEncoded:
    """Encoding runs before the write, so another session can delete the memory in between."""

    @pytest.fixture()
    def encoder(self, tmp_path: Path) -> TopicEncoder:
        class DeletedMeanwhile(TopicEncoder):
            done: bool = False

            def encode_pieces(self, text: str) -> list[list[float]]:
                if not self.done:
                    self.done = True
                    other = _real_vec_connection(tmp_path / "vec.db")
                    delete_memory(other, "m")
                    other.commit()
                    other.close()
                return super().encode_pieces(text)

        return DeletedMeanwhile()

    async def test_an_update_says_so_and_stores_no_vectors(
        self, conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoder: TopicEncoder,
    ) -> None:
        _add(conn, "m", [])
        conn.commit()
        monkeypatch.setattr(
            tools, "_get_deps", lambda: (_real_vec_connection(tmp_path / "vec.db"), encoder, MemorySettings()),
        )

        answer = await tools.tool_memory_update("m", content="about boats")

        assert answer == {"updated": False, "memory_id": "m", "error": "Memory not found"}
        assert _stored(conn) == (0, 0)
        assert conn.execute("SELECT COUNT(*) FROM memories_vec").fetchone()[0] == 0

    def test_a_merge_keeps_the_new_text_as_its_own_memory(
        self, conn: sqlite3.Connection, encoder: TopicEncoder,
    ) -> None:
        _add(conn, "m", [])
        replace_vector(conn, "m", TopicEncoder.topics["boats"])
        conn.commit()

        result = store_with_dedup(
            conn, encoder, content="about boats", type="lesson", tags=[], project_dir=PROJECT,  # type: ignore[arg-type]
        )

        assert result.action == "inserted"
        kept = get_memory(conn, result.memory_id)
        assert kept is not None and kept.content == "about boats"
        assert search_vec(conn, TopicEncoder.topics["boats"], top_k=5) == [
            (result.memory_id, pytest.approx(0.0, abs=1e-6)),
        ]


class TestChangedWhileTheMergedTextWasEncoded:
    """Encoding runs before the write, so another writer can change the memory in between (issue #93)."""

    @staticmethod
    def _merge(conn: sqlite3.Connection, tmp_path: Path, change: dict[str, object]) -> DedupResult:
        """Store a near-duplicate of "m" while another connection makes *change* to "m"."""

        class ChangedMeanwhile(TopicEncoder):
            done: bool = False

            def encode_pieces(self, text: str) -> list[list[float]]:
                if not self.done:
                    self.done = True
                    other = _real_vec_connection(tmp_path / "vec.db")
                    update_memory(other, "m", **change)
                    other.commit()
                    other.close()
                return super().encode_pieces(text)

        _add(conn, "m", [], content="boats are slow")
        update_memory(conn, "m", tags=["first"], metadata={"a": 1}, importance=5.0)
        replace_vector(conn, "m", TopicEncoder.topics["boats"])
        conn.commit()
        result = store_with_dedup(
            conn, ChangedMeanwhile(), content="about boats", type="lesson",  # type: ignore[arg-type]
            tags=["new"], metadata={"b": 2}, project_dir=PROJECT,
        )
        conn.commit()
        return result

    @pytest.mark.parametrize("change", [
        {"content": "boats are fast"},
        {"tier": "archived"},
        {"project_dir": "/projects/another"},
        {"tags": ["session-state"]},
    ], ids=["edited", "archived", "moved", "made a snapshot"])
    def test_the_change_stays_and_the_new_text_is_a_memory_of_its_own(
        self, conn: sqlite3.Connection, tmp_path: Path, change: dict[str, object],
    ) -> None:
        result = self._merge(conn, tmp_path, change)

        changed = get_memory(conn, "m")
        assert changed is not None
        assert {key: getattr(changed, key) for key in change} == change
        assert "about boats" not in changed.content
        assert result.action == "inserted"
        kept = get_memory(conn, result.memory_id)
        assert kept is not None and (kept.content, kept.tags) == ("about boats", ["new"])

    def test_tags_metadata_and_importance_changed_meanwhile_are_merged_too(
        self, conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        result = self._merge(conn, tmp_path, {"tags": ["second"], "metadata": {"c": 3}, "importance": 8.0})

        assert (result.action, result.memory_id) == ("merged", "m")
        merged = get_memory(conn, "m")
        assert merged is not None
        assert merged.content.startswith("boats are slow") and merged.content.endswith("about boats")
        assert (merged.tags, merged.metadata, merged.importance) == (["second", "new"], {"c": 3, "b": 2}, 9.0)


# ── Filling in what is missing ───────────────────────────────────────────


class TestIndexingWaitingMemories:
    def test_works_through_everything_newest_first_and_then_stops(self, conn: sqlite3.Connection) -> None:
        for i in range(5):
            _add(conn, f"m{i}", content=f"line {i}\napples" if i % 2 else "one line")
            conn.execute("UPDATE memories SET created_at = ? WHERE id = ?", (f"2026-01-0{i + 1}", f"m{i}"))
        conn.commit()
        assert [id for id, _ in memories_to_index(conn, 2)] == ["m4", "m3"]

        counts: list[int] = []
        while count := index_waiting_memories(conn, TopicEncoder(), limit=2):  # type: ignore[arg-type]
            counts.append(count)

        assert counts == [2, 2, 1]
        assert {id for id, _ in search_pieces(conn, _unit(0), top_k=5)} == {"m1", "m3"}

    def test_text_written_by_a_script_is_found_by_what_it_says_now(
        self, conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        store_with_dedup(conn, TopicEncoder(), content="about clocks", type="lesson", tags=[], project_dir=PROJECT)  # type: ignore[arg-type]
        conn.commit()
        plain = sqlite3.connect(tmp_path / "vec.db")
        plain.execute("UPDATE memories SET content = 'about boats', id = 'changed'")
        plain.execute(
            "INSERT INTO memories (id, content, type, created_at, updated_at, last_accessed) "
            "SELECT 'new', 'about apples', type, created_at, updated_at, last_accessed FROM memories",
        )
        plain.commit()
        plain.close()

        index_waiting_memories(conn, TopicEncoder())  # type: ignore[arg-type]

        nearest = {topic: search_vec(conn, vector, top_k=1) for topic, vector in TopicEncoder.topics.items()}
        assert nearest["boats"] == [("changed", pytest.approx(0.0, abs=1e-6))]
        assert nearest["apples"] == [("new", pytest.approx(0.0, abs=1e-6))]
        assert all(distance > 0.5 for _, distance in nearest["clocks"])

    async def test_an_update_gives_a_memory_the_vector_it_never_had(
        self, conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A script added it with plain SQLite. Once updated it no longer waits for the indexing.
        _add(conn, "m", [])
        conn.execute("DELETE FROM memories_vec")
        conn.commit()
        monkeypatch.setattr(
            tools, "_get_deps", lambda: (_real_vec_connection(tmp_path / "vec.db"), TopicEncoder(), MemorySettings()),
        )

        assert (await tools.tool_memory_update("m", content="about boats"))["updated"]

        assert memories_to_index(conn, 5) == []
        assert search_vec(conn, TopicEncoder.topics["boats"], top_k=1) == [("m", pytest.approx(0.0, abs=1e-6))]

    def test_a_memory_changed_meanwhile_waits_for_its_new_text(
        self, conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        _add(conn, "changed", content="old\napples")
        _add(conn, "deleted", content="old\napples")
        conn.commit()

        class BusyEncoder(TopicEncoder):
            """Another session writes while this one encodes."""

            def encode_pieces(self, text: str) -> list[list[float]]:
                other = _real_vec_connection(tmp_path / "vec.db")
                update_memory(other, "changed", content="new\nboats")
                delete_memory(other, "deleted")
                other.commit()
                other.close()
                return super().encode_pieces(text)

        index_waiting_memories(conn, BusyEncoder())  # type: ignore[arg-type]

        assert _stored(conn) == (0, 0)
        assert memories_to_index(conn, 10) == [("changed", "new\nboats")]


class TestServerStart:
    def test_every_batch_runs_until_none_is_left(self, monkeypatch: pytest.MonkeyPatch) -> None:
        batches = iter([16, 16, 3, 0])
        monkeypatch.setattr(server, "_index_one_batch", lambda: next(batches))
        asyncio.run(server._index_waiting_memories())
        assert next(batches, None) is None

    def test_a_failure_is_reported_and_does_not_reach_the_server(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        def fail() -> int:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(server, "_index_one_batch", fail)
        asyncio.run(server._index_waiting_memories())
        captured = capsys.readouterr()
        assert "database is locked" in captured.err
        assert captured.out == ""  # stdout is the protocol channel on stdio


# ── Cutting the text ─────────────────────────────────────────────────────


class WordModel:
    """A model whose tokens are words, so a test can count them."""

    max_seq_length: int | None = 12

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.tokenizer: object = self._Tokenizer()

    @property
    def read(self) -> list[str]:
        return [text for texts in self.calls for text in texts]

    class _Tokenizer:
        is_fast: bool = True

        def __call__(self, text: str, **_: object) -> dict:
            return {"offset_mapping": [m.span() for m in re.finditer(r"\S+", text)]}

        def num_special_tokens_to_add(self) -> int:
            return 2

    def encode(self, texts: list[str], normalize_embeddings: bool) -> SimpleNamespace:
        self.calls.append(texts)
        return SimpleNamespace(tolist=lambda: [[float(len(t.split()))] for t in texts])


class TestCuttingTheText:
    @pytest.fixture()
    def model(self, monkeypatch: pytest.MonkeyPatch) -> WordModel:
        word_model = WordModel()
        monkeypatch.setattr(EmbeddingEncoder, "_load_model", lambda self: word_model)
        monkeypatch.setattr(encoder_module, "_PIECE_TOKENS", 6)
        monkeypatch.setattr(encoder_module, "_PIECE_OVERLAP", 2)
        return word_model

    @pytest.mark.parametrize("words", [0, 1, 9, 10])
    def test_a_text_the_model_reads_in_full_has_no_pieces(self, model: WordModel, words: int) -> None:
        assert EmbeddingEncoder().encode_pieces(" ".join(["w"] * words)) == []

    @pytest.mark.parametrize("words", range(11, 40))
    def test_the_pieces_cover_every_word_and_overlap(self, model: WordModel, words: int) -> None:
        text: list[str] = [f"w{i}" for i in range(words)]
        EmbeddingEncoder().encode_pieces("  ".join(text))
        pieces: list[list[str]] = [piece.split() for piece in model.read]

        assert max(len(piece) for piece in pieces) <= 6
        assert pieces[0][0] == "w0" and pieces[-1][-1] == text[-1]
        for before, after in zip(pieces, pieces[1:]):
            assert before[-2:] == after[:2]
            assert len(after) > 2, "a last piece that repeats the one before it adds nothing"

    def test_each_piece_gets_its_own_vector_in_order(self, model: WordModel) -> None:
        vectors = EmbeddingEncoder().encode_pieces(" ".join(["w"] * 100))
        assert vectors == [[float(len(piece.split()))] for piece in model.read]
        assert len(vectors) == 25

    def test_a_search_can_go_between_the_pieces_of_a_long_memory(
        self, model: WordModel, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        encoder = EmbeddingEncoder()
        searched: list[int] = []  # how much had been encoded when each search got through

        def pause(_: float) -> None:
            before: int = len(model.read)
            search = threading.Thread(target=lambda: encoder.encode("a question"))
            search.start()
            search.join(timeout=5)
            assert not search.is_alive(), "the search waits for the whole memory"
            searched.append(before)

        monkeypatch.setattr(encoder_module.time, "sleep", pause)
        encoder.encode_pieces(" ".join(["w"] * 100))
        assert len(searched) > 1
        assert max(len(texts) for texts in model.calls if isinstance(texts, list)) <= 8

    @pytest.mark.parametrize("kind", ["not-fast", "no-tokenizer", "no-limit"])
    def test_a_model_it_cannot_cut_for_still_stores_memories(self, model: WordModel, kind: str) -> None:
        if kind == "not-fast":
            model.tokenizer = object()  # not even callable, like sentence-transformers' own
        elif kind == "no-tokenizer":
            del model.tokenizer
        else:
            model.max_seq_length = None
        assert EmbeddingEncoder().encode_pieces(" ".join(["w"] * 100)) == []


# ── Words ────────────────────────────────────────────────────────────────


class TestFullTextQuery:
    """A query matches on any of its words, best matches first."""

    @pytest.fixture()
    def corpus(self, db_conn: sqlite3.Connection) -> sqlite3.Connection:
        for id, content in {
            "both": "the harbour crane needs grease",
            "one": "grease the hinges and then check the hinges again next month",
            "none": "nothing to see here",
        }.items():
            _add(db_conn, id, content=content)
        return db_conn

    def test_a_sentence_matches_without_every_word_present(self, corpus: sqlite3.Connection) -> None:
        found = search_fts(corpus, "why does the harbour crane want so much grease lately?")
        assert [id for id, _ in found] == ["both", "one"]

    def test_common_words_do_not_match_on_their_own(self, corpus: sqlite3.Connection) -> None:
        assert [id for id, _ in search_fts(corpus, "what about the crane")] == ["both"]

    def test_a_query_of_common_words_alone_still_searches(self, corpus: sqlite3.Connection) -> None:
        assert [id for id, _ in search_fts(corpus, "here")] == ["none"]

    def test_only_the_first_words_of_a_very_long_query_count(self, corpus: sqlite3.Connection) -> None:
        filler: str = " ".join(f"word{i}" for i in range(200))
        assert [id for id, _ in search_fts(corpus, f"crane {filler}")] == ["both"]
        assert search_fts(corpus, f"{filler} crane") == []

    def test_other_spellings_of_a_word_do_not_use_up_the_limit(self, corpus: sqlite3.Connection) -> None:
        spellings: list[str] = ["".join(letters) for letters in product(*zip("unseen", "UNSEEN"))]
        assert len(spellings) > 40
        assert [id for id, _ in search_fts(corpus, f"{' '.join(spellings)} crane")] == ["both"]

    @pytest.mark.parametrize("query", ["", "  ", "?!", '"" * ()', "— … ·", "- / ,"])
    def test_punctuation_alone_finds_nothing_and_does_not_fail(self, corpus: sqlite3.Connection, query: str) -> None:
        assert search_fts(corpus, query) == []

    @pytest.mark.parametrize("query", ["hinges/crane", "crane.txt", "missing-crane", "a@crane", "crane\u2019s"])
    def test_words_joined_by_punctuation_each_count(self, corpus: sqlite3.Connection, query: str) -> None:
        assert "both" in [id for id, _ in search_fts(corpus, query)]

    @pytest.mark.parametrize("query", [
        'crane"', "crane AND", "NOT crane", "NEAR(crane)", "crane*", "content:crane", "/crane/",
        "crane\0more", "\0crane", "crane \ud800",
    ])
    def test_query_syntax_is_read_as_plain_words(self, corpus: sqlite3.Connection, query: str) -> None:
        assert "both" in [id for id, _ in search_fts(corpus, query)]
