"""Words too common to say what a query is about.

Used by the full-text query (:mod:`claude_memory.db.queries`) and by the
keyword-overlap signal (:mod:`claude_memory.retrieval.reranker`).
"""

STOP_WORDS: frozenset[str] = frozenset({
    # Wh-question words
    "what", "when", "where", "who", "whom", "whose", "why", "how", "which",
    # Auxiliaries / modals
    "did", "do", "does", "done", "was", "were", "is", "are", "am", "be",
    "been", "being", "have", "has", "had", "having",
    "can", "could", "shall", "should", "will", "would", "may", "might", "must",
    # Articles
    "the", "a", "an",
    # Common pronouns
    "i", "me", "my", "mine", "myself",
    "you", "your", "yours", "yourself", "yourselves",
    "he", "him", "his", "himself",
    "she", "her", "hers", "herself",
    "it", "its", "itself",
    "we", "us", "our", "ours", "ourselves",
    "they", "them", "their", "theirs", "themselves",
    "this", "that", "these", "those",
    # Prepositions
    "in", "on", "at", "to", "for", "of", "with", "by", "from", "about",
    "into", "onto", "upon", "over", "under", "through", "between", "among",
    "after", "before", "during", "since", "until", "till", "up", "down",
    "out", "off",
    # Conjunctions / connectives
    "and", "or", "but", "nor", "so", "yet", "if", "then", "else",
    "as", "than", "because", "although", "though", "while",
    # Relative / determiners / negation
    "there", "here", "some", "any", "all", "each", "every",
    "no", "not", "never", "always", "also", "too", "very", "really",
    "just", "only", "even",
    # Temporal filler
    "ago", "last", "now", "today", "yesterday", "tomorrow", "soon",
})
