"""Embedding encoder — thin, thread-safe wrapper around sentence-transformers."""

from __future__ import annotations

import threading
import time
from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer

_DEFAULT_MODEL = "all-MiniLM-L6-v2"

# Size and overlap of the windows encode_pieces() cuts, in tokens (issue #91).
_PIECE_TOKENS: int = 128
_PIECE_OVERLAP: int = 24

# How many are encoded before another thread gets its turn.
_PIECES_AT_ONCE: int = 8


class EmbeddingEncoder:
    """Lazy-loading, thread-safe encoder backed by a sentence-transformers model.

    The underlying ``SentenceTransformer`` is loaded on first call to
    :meth:`encode` or :meth:`encode_batch`, keeping import-time fast.

    Parameters
    ----------
    model_name:
        Any model identifier accepted by ``sentence_transformers.SentenceTransformer``.
        Defaults to ``all-MiniLM-L6-v2`` (384-dim, fast, good quality).
    """

    def __init__(self, model_name: str = _DEFAULT_MODEL) -> None:
        self._model_name = model_name
        self._model: SentenceTransformer | None = None
        self._lock = threading.Lock()
        # One text at a time. The tokenizer raises "Already borrowed" when two
        # threads use it at once, and memories are indexed in a second thread
        # while searches run.
        self._encode_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _load_model(self) -> SentenceTransformer:
        """Load the model inside the lock (double-checked locking pattern)."""
        if self._model is None:
            with self._lock:
                # Re-check after acquiring the lock.
                if self._model is None:
                    try:
                        from sentence_transformers import SentenceTransformer
                    except ImportError as exc:
                        raise ImportError(
                            "sentence-transformers is required for embedding support. "
                            "Install it with:  pip install sentence-transformers"
                        ) from exc
                    self._model = SentenceTransformer(self._model_name)
        return self._model

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def dimension(self) -> int:
        """Return the dimensionality of the embedding vectors produced by the model."""
        model = self._load_model()
        dimension: int = model.get_sentence_embedding_dimension()  # type: ignore[assignment]
        return dimension

    def encode(self, text: str) -> list[float]:
        """Encode a single piece of text into a unit-length embedding vector.

        The model reads only the first ``max_seq_length`` tokens and drops the
        rest without a warning; :meth:`encode_pieces` covers a longer text.

        Parameters
        ----------
        text:
            The text to encode.

        Returns
        -------
        list[float]
            A normalised (L2-norm = 1) embedding vector suitable for cosine
            similarity comparisons.
        """
        model = self._load_model()
        with self._encode_lock:
            embedding = model.encode(text, normalize_embeddings=True)
        return embedding.tolist()  # type: ignore[union-attr]

    def encode_pieces(self, text: str) -> list[list[float]]:
        """Encode overlapping windows that together cover all of *text*.

        Returns an empty list when :meth:`encode` already reads the whole text,
        so a short memory costs nothing extra. The windows are shorter than the
        model allows, because a vector of one point is closer to a question
        about that point than a vector of several.

        Also empty for a model that reads a text of any length, and for one whose
        tokenizer cannot say where in the text each token is. Memories are then
        searched by what :meth:`encode` reads.
        """
        model = self._load_model()
        tokenizer = getattr(model, "tokenizer", None)
        if not getattr(tokenizer, "is_fast", False) or model.max_seq_length is None:
            return []
        with self._encode_lock:
            spans: list[tuple[int, int]] = tokenizer(
                text,
                add_special_tokens=False,
                return_offsets_mapping=True,
                truncation=False,
                verbose=False,
            )["offset_mapping"]
            room: int = model.max_seq_length - tokenizer.num_special_tokens_to_add()
            if len(spans) <= room:
                return []
            size: int = min(_PIECE_TOKENS, room)
            step: int = size - min(_PIECE_OVERLAP, size // 2)
            pieces: list[str] = [
                text[spans[start][0]:spans[min(start + size, len(spans)) - 1][1]]
                for start in range(0, len(spans) - (size - step), step)
            ]
        vectors: list[list[float]] = []
        for start in range(0, len(pieces), _PIECES_AT_ONCE):
            with self._encode_lock:
                embeddings = model.encode(
                    pieces[start:start + _PIECES_AT_ONCE], normalize_embeddings=True,
                )
            vectors.extend(embeddings.tolist())  # type: ignore[union-attr]
            # A lock goes to whoever asks first, which is this thread again unless
            # it pauses. Memories are indexed in the background, and a search must
            # not wait for all of a long one.
            time.sleep(0.001)
        return vectors

    def encode_batch(self, texts: list[str]) -> list[list[float]]:
        """Encode multiple texts in one call (batched for efficiency).

        Parameters
        ----------
        texts:
            A list of strings to encode.

        Returns
        -------
        list[list[float]]
            One normalised embedding vector per input text.
        """
        if not texts:
            return []
        model = self._load_model()
        with self._encode_lock:
            embeddings = model.encode(texts, normalize_embeddings=True)
        return embeddings.tolist()  # type: ignore[union-attr]


@lru_cache(maxsize=4)
def get_encoder(model_name: str = _DEFAULT_MODEL) -> EmbeddingEncoder:
    """Return a cached :class:`EmbeddingEncoder` singleton for *model_name*.

    Using :func:`functools.lru_cache` ensures at most one encoder instance
    per model name across the process lifetime.
    """
    return EmbeddingEncoder(model_name=model_name)
