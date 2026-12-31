# johnny-five

> "Need more input!" — *Short Circuit* (1986)

Persistent memory system for Claude Code and Codex. It gives coding agents long-term memory across conversations with semantic search, automatic deduplication, and intelligent aging.

Built on SQLite + FTS5 + [sqlite-vec](https://github.com/asg017/sqlite-vec) with local embeddings via [sentence-transformers](https://www.sbert.net/).

> **Adopting this in your own environment?**
>
> - **Claude Code:** clone this repo, open Claude Code in the clone, and run [`/integrate`](.claude/commands/integrate.md).
> - **Codex:** clone to the canonical local path, then run `python setup/scripts/install-codex.py --dry-run` followed by `--install`. The installer merges only Johnny-Five-owned handlers and preserves unrelated global hooks.
> - **Updating?** Installed hooks are copies, so a pull does not change them. `python setup/scripts/deploy_hooks.py` says what is behind and `--deploy` updates it, for both clients: [Keeping installed hooks current](docs/INTEGRATION.md#keeping-installed-hooks-current).
> - **Don't have it cloned yet?** Use the [Canned Claude prompt](#canned-claude-prompt) below — paste into a fresh Claude Code session and it'll handle the clone + setup.
> - **Want to read first or set up by hand?** [`docs/INTEGRATION.md`](docs/INTEGRATION.md) is the three-tier walkthrough; [`docs/BEST_PRACTICES.md`](docs/BEST_PRACTICES.md) covers the discipline rules with citations.

## Documentation

| Doc | Audience | Purpose |
|---|---|---|
| [`docs/INTEGRATION.md`](docs/INTEGRATION.md) | Humans | Three-tier setup walkthrough (architectural reference) |
| [`docs/CLAUDE_MD_SNIPPETS.md`](docs/CLAUDE_MD_SNIPPETS.md) | `/integrate` + humans | Exact marker-bracketed blocks for global + project CLAUDE.md |
| [`docs/AGENTS_MD_SNIPPETS.md`](docs/AGENTS_MD_SNIPPETS.md) | Codex + humans | Global and project AGENTS.md guidance |
| [`docs/BEST_PRACTICES.md`](docs/BEST_PRACTICES.md) | Humans | Discipline rules with research citations (MemGPT, Generative Agents, MCP spec) |
| [`docs/BACKUP_AND_RESTORE.md`](docs/BACKUP_AND_RESTORE.md) | Operators | Volume snapshot, JSON export/import, scheduled, disaster recovery |
| [`docs/AGENT_NOTES.md`](docs/AGENT_NOTES.md) | Future Claude sessions | Gotchas, failure modes, what NOT to do (grep-bait) |
| [`.claude/commands/integrate.md`](.claude/commands/integrate.md) | Claude (via `/integrate`) | Self-contained runbook — state detection, install, verify |
| [`setup/cron/README.md`](setup/cron/README.md) | Operators | Scheduled-backup examples for Linux / macOS / Windows |

## Canned Claude prompt

Paste either prompt into a fresh Claude Code session to bootstrap the integration. The session does **not** need to be inside the johnny-five repo.

**Prompt A — full setup (clone + integrate):**

```text
Set up the johnny-five persistent memory MCP server for my Claude Code environment.

1. Clone https://github.com/coreConvention/johnny-five.git into a directory I'll specify
   (ask me where via AskUserQuestion; default to ~/johnny-five). Skip cloning if it
   already exists at that path.
2. cd into the cloned directory.
3. Read .claude/commands/integrate.md completely before acting. Then execute it
   end to end: state detection → ask scope (global / project / both) → install
   Docker container, hooks, MCP wiring, global CLAUDE.md snippet → verification suite.
4. Use AskUserQuestion at every decision point. Don't skip the verification step.
5. After integration finishes, point me at docs/BEST_PRACTICES.md and
   docs/BACKUP_AND_RESTORE.md for next steps.

Prerequisites I'll have ready: Docker installed and running. If anything else is
missing, tell me what to install — don't try to install system-level tooling yourself.
```

**Prompt B — already cloned, just run /integrate:**

```text
I have the johnny-five repo cloned at <path>. Open it and run the /integrate
slash command. Read .claude/commands/integrate.md fully before acting, ask me
the scope question (global / project / both), then execute end to end with
verification. Use AskUserQuestion for any forks.
```

Either prompt assumes Claude Code is running and Docker is installed. The integration touches `~/.claude/CLAUDE.md`, `~/.claude/settings.json`, `~/.claude/mcp.json`, and `~/.claude/hooks/` — review the diff Claude proposes before approving file writes.

## Quick Start

> **There is no published image** — johnny-five is built locally. The first build
> installs `build-essential` and pre-downloads the `all-MiniLM-L6-v2` embedding
> model (~80–100 MB) into the image, so it can take a few minutes; subsequent
> builds reuse the Docker layer cache, and the running container never re-downloads
> the model.

### 1. Build the image

```bash
docker build -t johnny-five:latest .
```

### 2. Start the server (SSE — recommended)

```bash
docker volume create johnny-five-data   # one-time: compose declares the volume `external`
docker compose up -d                    # serves SSE on http://localhost:8787/sse/
```

A single long-lived HTTP server on port `8787` serves **all** of your projects, git
worktrees, and Cowork/Desktop sessions concurrently against one database, and never
pays the embedding-model cold-start twice. This is the recommended setup.

> Prefer a single embedded process with no open port (one session at a time)? See
> [Alternative Transports → stdio](#alternative-transports).

### 3. Connect your client

| Surface | Claude Code | Codex |
|---|---|---|
| Project MCP | `.mcp.json` | `.codex/config.toml` |
| Global instructions | `~/.claude/CLAUDE.md` | `~/.codex/AGENTS.md` |
| Project instructions | `CLAUDE.md` | `AGENTS.md` |
| Global hooks | `~/.claude/settings.json` | `~/.codex/hooks.json` |
| Hook scripts | `~/.claude/hooks/` | `~/.codex/hooks/` |
| Trust review | Claude settings flow | Codex `/hooks` |

For Claude Code, add this to the project MCP configuration:

Add to your project's `.mcp.json` (or your global `~/.claude.json`):

```json
{
  "mcpServers": {
    "johnny-five": {
      "type": "sse",
      "url": "http://localhost:8787/sse/"
    }
  }
}
```

> **Use the trailing slash** (`/sse/`). A bare `/sse` 307-redirects to `/sse/`, and
> most SSE clients don't follow redirects on streaming GETs.

> **Any other MCP client:** the same server also speaks **Streamable HTTP** at
> `http://localhost:8787/mcp` — the transport that replaced SSE in the MCP spec's
> 2025-03-26 revision. Point anything offering a "Streamable HTTP" or "HTTP" option
> there; n8n's MCP nodes, for instance, already label the SSE choice "Server Sent
> Events (Deprecated)". No trailing slash needed — `/mcp` and `/mcp/` both resolve.
> See [Alternative Transports](#alternative-transports).

For Codex, copy the exact pinned stanza from [`setup/codex/config.toml.snippet`](setup/codex/config.toml.snippet) into the project's `.codex/config.toml`. It connects through `supergateway@3.4.3` to the same SSE endpoint. Start a fresh task after changing MCP configuration.

### 4. Disable Claude Code's built-in memory (recommended)

johnny-five is meant to be your **single** memory store. Claude Code also ships a
native auto-memory feature; leaving it on splits memories across two stores. Merge
this top-level key into `~/.claude/settings.json` (merge — don't overwrite the file):

```json
{
  "autoMemoryEnabled": false
}
```

This stops Claude Code's auto-memory from reading or writing its own store, so all
persistent memory flows through the `memory_*` tools. The `/memory` command still
works; only the automatic capture path is disabled. (The `/integrate` command can
set this for you.)

## MCP Tools

| Tool | Description |
|------|-------------|
| `memory_store` | Store a memory with automatic near-duplicate detection and merge |
| `memory_search` | Find memories by meaning and by exact words, anywhere in their text. Recency, frequency and importance only break near-ties |
| `memory_recall` | Session-start recall — loads high-importance memories + semantically relevant context |
| `memory_update` | Update content, importance, tags, type, or project scope (content changes re-embed automatically; a scope move keeps the old scope in metadata). Optional `expected_content_sha256` makes it write only if the content is still what you read; see [Conditional updates](#conditional-updates) |
| `memory_forget` | Archive (soft delete) or permanently delete a memory |
| `memory_consolidate` | Cluster and summarize cold-tier memories |
| `memory_stats` | Database statistics by type and tier |
| `memory_why` | Provenance and lineage of one memory (does not count as a retrieval) |
| `memory_aging` | Run one importance decay and tier re-evaluation cycle. Not routine maintenance: it cannot be undone, and run daily it archives almost everything nobody reads within nine months ([#78](https://github.com/coreConvention/johnny-five/issues/78)) |

`memory_search`, `memory_recall`, `memory_stats` and `memory_why` advertise the MCP
`readOnlyHint` annotation, so clients that gate writes (e.g. Claude Code plan mode)
run them without a permission prompt. The other tools change the corpus and do not
carry it. `tests/test_tool_annotations.py` pins this split.

A memory that `memory_search` or `memory_recall` returns counts as used: its `access_count`
goes up and its `last_accessed` becomes now, and both raise its rank. Pass
`record_access: false` for a read nobody chose to make. The session-start and pre-compaction
hooks and the lookup before a tool call do, so a memory is not ranked higher only because a hook
listed it. The two lookups for a prompt count: the user's own words are the query.

### Memory Types

| Type | Purpose |
|------|---------|
| `user` | User profile, preferences, expertise level |
| `feedback` | Corrections and behavioral guidance |
| `project` | Project context, goals, decisions |
| `reference` | Pointers to external resources |
| `lesson` | Mistakes made and rules to prevent them |

## Memory Dashboard

A read-only web view of the corpus, served as a **separate process** from the MCP
server against the same database. Nothing about the MCP transport changes when it
runs.

```bash
docker compose up -d johnny-five-dashboard   # http://127.0.0.1:8788
# or, without Docker:
johnny-five --transport api --port 8788
```

It exposes mutating endpoints (archive, importance edit), so the host port is
published on `127.0.0.1` only — keep it host-local.

### Views

| View | What it answers |
| --- | --- |
| **Browse** | What is in the corpus? Sortable table with tier/type filters and presets for never-retrieved, top-retrieved, and unscoped memories. |
| **3D graph** | How is the knowledge *shaped*? Every memory as a point placed by meaning. |
| **Reconcile** | What is near-duplicate or contradictory? Confirm to supersede + archive the older memory. |

### The 3D graph

Memories are positioned by semantic similarity, so **distance on screen means
distance in meaning** — searching for a topic lights up a tight cluster rather
than scattered points. Colour is the memory type, size is importance, and fade is
tier. Click any point for its full text.

Because the corpus has no explicit edges (`supersedes` / `consolidated_from` are
only written by a confirmed reconciliation, so they are empty until you run one),
every relationship shown is **derived**. Switch between them with the *links show*
control:

| Mode | Links memories that … |
| --- | --- |
| `semantic` | say similar things — from the embeddings, so it finds relatives sharing no words |
| `tags` | you labelled alike; tags are IDF-weighted, so a rare tag counts far more than a ubiquitous one |
| `project` | come from the same project, linked to their closest relatives within it |
| `time` | were captured in the same burst of work |

Layout is `tsne` (default), `umap`, or `pca`. Measured on a real 2,932-memory
corpus, as the fraction of each point's 10 nearest neighbours that survive the
projection to 3D:

| Layout | Neighbours kept | Cold build |
| --- | --- | --- |
| `tsne` | **0.42** | ~6 s |
| `umap` | 0.34 | ~22 s (first run pays a numba JIT) |
| `pca` | 0.05 | <1 s |

**PCA is offered only as a fast option and is labelled low-quality for a
reason** — it keeps about 5% of each point's neighbourhood, which still renders
as a plausible-looking cloud while meaning essentially nothing. Worth knowing:
UMAP scores *lower* than t-SNE here despite the usual reputation. The metric
only measures local structure, which is UMAP'''s weaker suit; reach for it when
you care about how clusters sit relative to one another rather than about who
each memory'''s immediate neighbours are.

Layouts are computed once over the whole corpus and cached on disk under
`<db-dir>/_graph_cache/`, keyed by corpus membership. Filtering in the UI only
changes what is *visible* — it never recomputes positions, so points never move
between views.

### REST API

Full schema at `/docs`. Beyond the browse/mutate routes:

| Route | Purpose |
| --- | --- |
| `GET /api/v1/graph` | Nodes + one mode of derived edges. Params: `projection`, `edges`, `threshold`, `k`. |
| `GET /api/v1/memories/{id}` | One memory in full. |
| `GET /api/v1/memories/{id}/why` | Provenance and lineage, without content. |
| `GET /api/v1/stats` | Aggregate counts by type and tier. |

Both read routes deliberately **do not** bump `access_count`. Retrieval frequency
is one of the signals that ranks memories, so an inspection surface that counted
as a retrieval would distort the very ordering it exists to show you.

### Conditional updates

`PATCH /api/v1/memories/{id}` and `memory_update` replace a memory's whole
content. Two callers that read the same memory, each change one part and write it
back would otherwise erase each other with no error: the later write wins. To
write only if nobody changed the memory since you read it, send the hash of the
content you read:

1. Read the memory. `GET /api/v1/memories/{id}` and `memory_search` results carry
   `content_sha256`: the lower-case hex SHA-256 of the content's UTF-8 bytes.
2. Send it back as `expected_content_sha256` with your update.

| Outcome | REST | MCP `memory_update` |
| --- | --- | --- |
| Content unchanged, write made | `200` `{"updated": true, "memory_id": ..., "condition_checked": true}` | same object |
| Content changed since you read it, nothing written | `409` with a plain message | `{"updated": false, "conflict": true, "error": ...}` |
| Not 64 hex characters | `422` | `{"updated": false, "error": ...}` |

On a conflict, read the memory again and apply your edit to the current content.
The comparison is part of the `UPDATE` statement, so a write that lands while
your update is re-embedding is caught too. The condition guards the content only,
whatever fields the update sets. With no condition an update behaves exactly as it
always has.

**Check for `condition_checked: true`.** Unknown fields in a `PATCH` body are
ignored, so a server older than this option would make the write unconditionally
and answer without that key. Its absence on a success means the condition was not
checked. (The route keeps ignoring unknown fields rather than refusing them,
because refusing them would change the answer for callers that send no condition.
An older MCP server refuses the unknown argument outright and writes nothing.)

## How It Works

### Multi-Signal Retrieval

Every search combines five signals into a composite score, at most 1.30 with the default weights:

| Signal | `memory_recall` | `memory_search` | Description |
|--------|--------|--------|-------------|
| Semantic similarity | 0.45 | 0.71 | Cosine similarity between the query and the closest part of the memory |
| Keyword overlap | 0.30 | 0.48 | Share of the query's words the memory contains, without common words and words of one or two letters (`v2` and `42` do count); in `memory_search` a rare word counts for more than a common one |
| Recency | 0.20 | 0.04 | Exponential decay based on days since last access |
| Frequency | 0.10 | 0.02 | Log-scaled access count |
| Importance | 0.25 | 0.05 | User-assigned score (0-10), decays daily at 0.995x |

Session start (`memory_recall`) uses the configured weights as they are: it often has little to match on, so what is recent and important matters. In `memory_search` someone asked for something, so the match decides. `MEMORY_SEARCH_PRIOR_SCALE` (default 0.2) is the share of the last three weights that a search keeps; the rest moves to the first two, and the total stays the same.

### Long memories are searched in full

The embedding model reads 256 tokens (roughly 900 characters) and silently ignores the rest. A longer memory therefore also gets a vector for each overlapping 128-token piece of its text, and a search scores it by whichever part is closest. Near-duplicate detection and the graph still compare whole memories. With another `MEMORY_MODEL_NAME` this works if its tokenizer reports where each token is, as the "fast" Hugging Face ones do; otherwise a memory is searched by what the model reads of it.

Storing, updating, merging and importing memories stores their pieces too. A script that changes a memory's text directly in the database removes them. Memories that have none, for example after such a change or an upgrade, get all their vectors again in the background when the server starts, newest first. Search works meanwhile and finds those by their opening and their words, as before. On a database of 11,000 memories this took about 12 minutes and added about 100 MB.

### Three-Tier Aging

Memories move through tiers based on access patterns and importance:

```
hot  →  warm  →  cold  →  archived
 ↑       ↑       ↑
 └───────┴───────┘  (re-promoted on access or importance increase)
```

- **Hot**: Frequently accessed or recently created. No similarity threshold.
- **Warm**: Not accessed in 30+ days. No similarity threshold; it ranks lower because it is older and less read.
- **Cold**: Low importance, not accessed in 180+ days. Must exceed 0.90 similarity.
- **Archived**: Effectively deleted but recoverable. Not returned in searches.

### Dedup on Write

When storing a memory, the system checks for near-duplicates (cosine distance < 0.15). If found, it merges the new content into the existing memory and returns `"action": "merged"` instead of `"inserted"`:

- Text the memory already contains (identical, or a substring) leaves it unchanged; only tags and metadata merge.
- Text that contains the whole memory replaces it rather than repeating it.
- Anything else is appended after a `--- merged update ---` marker, importance is bumped by 1, and the memory is re-embedded. Past `MEMORY_MERGE_MAX_CHARS` (default 4000), the oldest merged additions are dropped; the first version and the newest addition are always kept, so a recurring store cannot grow one memory without limit.

If someone else changes the memory while the merge is being prepared, their change stays and the new text is stored as a memory of its own.

A memory or a search text may have at most 100,000 characters. A longer one is refused with an error (HTTP 413) and nothing is stored, because encoding it would hold up every other session.

Archived memories are never merge targets, so a forgotten or superseded memory stays archived. Session-state snapshots (tagged `session-state`, `precompact` or `kind:session-state`) are never merged: a snapshot close to an earlier snapshot is inserted as a new memory that supersedes it, the earlier one is archived, and the call returns `"action": "replaced"` with the archived id in `superseded`. Snapshots and other memories are never merge targets for each other. The session-start resume shows the newest snapshot by creation time, which a merge would leave at the first snapshot's time.

## Benchmarks

> These numbers were measured before searches read long memories in full and ranked by relevance first ([#91](https://github.com/coreConvention/johnny-five/issues/91)); they have not been run again since.

johnny-five's retrieval pipeline is measured against three published memory benchmarks using the same datasets and methodology mempalace reports their numbers on. Full methodology, per-category breakdowns, and reproducibility commands live in [`benchmarks/BENCHMARKS.md`](benchmarks/BENCHMARKS.md).

| Benchmark | Metric | johnny-five κ=0 | **johnny-five κ=0.30** | mempalace (published) |
|---|---|---|---|---|
| LoCoMo (1986 Qs, session granularity) | R@10 | 60.29% | **85.17%** | 60.3% raw / 88.9% hybrid v5 |
| ConvoMem (~250 items, 5 cats loaded) | Avg recall | 92.87% | **92.93%** | 92.9% |
| MemBench (8500 items, 10 cats, movie) | R@5 | — | **81.82%** | 80.3% |

Headline takeaways:

- **Raw pipelines match exactly.** johnny-five at κ=0 hits mempalace's published raw numbers on both LoCoMo (60.29 vs 60.3) and ConvoMem (92.87 vs 92.9) — validates that our retrieval pipeline, embedding model (`all-MiniLM-L6-v2`), and recall metric are semantically equivalent to their reference.
- **The κ keyword-boost delivers +24.88pp on session-granularity retrieval** (LoCoMo), basically zero on message/turn-granularity (ConvoMem). Makes sense: keyword overlap rescues entity mentions inside multi-turn session documents, adds little when each doc is already one sentence.
- **Beats mempalace on MemBench** by 1.5pp overall (81.82% vs 80.3%), winning on 7 of 10 categories including the hardest (noisy, post_processing, conditional, highlevel_rec).

## johnny-five vs mempalace

Both are open-source, MIT-licensed, local-first memory systems for LLM agents. They solve overlapping problems with different bets. This section is the honest comparison so you can pick the right one for your use case.

### At a glance

| | **johnny-five** | **mempalace** |
|---|---|---|
| Primary target | Claude Code and Codex through one SSE service | Claude Code, Codex, general LLM agents |
| MCP tool surface | **8 tools** (store / search / recall / update / forget / aging / consolidate / stats) | 29 tools (palace + drawer + wing + room + hall + kg + diary + tunnel operations) |
| Store-call semantics | One `memory_store` with `type`, `tags`, `importance`, `metadata` | Separate `add_drawer` / `diary_write` / `kg_add` per content class |
| Storage format | Digests of any length (model-authored), indexed in full | Verbatim chunks, 800 chars (no paraphrase) |
| Retrieval signals | α·sem + β·rec + γ·freq + δ·imp + κ·lex (5 signals, env-var configurable) | semantic + keyword + temporal + name + quoted-phrase boosts (hybrid v5) |
| Optional LLM rerank | Not implemented (clean extension point in `rerank()`) | Haiku/Sonnet rerank → near-100% on LongMemEval |
| DB engine | SQLite + sqlite-vec + FTS5 (one file, one volume) | ChromaDB |
| Ontology | Flat `project_dir` scoping + free-form tags | Wings / Rooms / Halls / drawers + knowledge-graph nodes |
| Dedup | Automatic at write (cosine-similarity merge) | Explicit `check_duplicate` tool |
| Persistence | Single docker volume (`johnny-five-data`) | ChromaDB store + KG SQLite |
| LLM calls by default | Zero | Zero for core path; optional for rerank/palace |

### Choose johnny-five if …

- You live primarily in Claude Code and want memory to *disappear* into the workflow — small tool surface = small schema overhead in Claude's context window.
- You want short, model-authored memories (corrections, lessons, preferences) rather than archiving full conversation transcripts.
- You care about dedup-on-write because you'll be storing many similar corrections over time.
- You want a one-container deployment (the johnny-five image is the runtime; the named volume is the database).
- You'd rather tune five weights via `MEMORY_*` env vars than navigate a Wing/Room/Hall ontology.

### Choose mempalace if …

- You want the strongest possible retrieval numbers and are willing to pay for an optional LLM rerank (~$0.001/query with Haiku).
- You need verbatim conversation preservation — every word of every session stays searchable, nothing discarded.
- You work across multiple LLM frameworks (Claude Code, Codex, Anthropic SDK, Mastra, etc.) and want one memory server under all of them.
- You want rich cross-domain navigation — tunnels between wings, knowledge-graph relations with validity windows, diary summaries.
- You're comfortable with a larger tool surface (29 tools) and the spatial metaphor (wings/rooms/halls) that mempalace's literature leans on.

### Pros and cons, explicitly

**johnny-five strengths**
- **Low token cost in context.** 8-tool schemas × short descriptions keep Claude's token budget free for the actual work. Mempalace's 29 tools are individually small but stack up in every system prompt.
- **Simple type taxonomy** (`user | feedback | project | reference | lesson`). Claude doesn't have to decide between drawer / diary / kg / wing / room at every write.
- **Automatic dedup at store time.** No separate round-trip tool; near-duplicates merge transparently and bump importance.
- **Env-var weight tuning.** Every scoring knob is a `MEMORY_*` env var — no code changes needed to experiment with signal weights.
- **Benchmark-verified against mempalace's own reference.** Raw pipelines match exactly; +1.5pp over mempalace on MemBench; within 4pp of their hybrid-v5 on LoCoMo with only one of their three boost signals ported.

**johnny-five limitations**
- **No LLM rerank** (yet). Mempalace's +0.6–5pp jumps on LongMemEval/LoCoMo with Haiku rerank are out of reach until someone implements it in `rerank()`.
- **No quoted-phrase or person-name boosts.** These would close most of the ~3.7pp gap to mempalace hybrid v5 on LoCoMo.
- **No verbatim storage.** If you need raw transcripts searchable, johnny-five is the wrong tool — memories are compressed to a digest on write. (Clean extension point: the `summary` column is unused today; a `raw_transcript` column + separate retrieval table would layer on.)
- **No cross-project navigation.** Memories are strictly scoped by `project_dir`; there's no equivalent to mempalace's wing tunnels.
- **No knowledge graph.** Entities and relations live as free-form tags — no validity windows, no explicit timeline, no graph queries.

**mempalace strengths**
- **Highest published retrieval scores.** 96.6% raw / 99.4–100% with rerank on LongMemEval; 88.9% hybrid v5 on LoCoMo without rerank.
- **Verbatim text preserved.** No information ever discarded — you can answer any question about *any* past conversation word, not just what a model decided to remember.
- **Richer architecture surface.** Palace/rooms/wings/tunnels, knowledge graph, diary summaries, agent directories — all addressable as MCP tools.
- **LLM rerank path.** Pay per query for near-perfect retrieval when you need it.
- **Framework-agnostic server.** The SSE endpoint works with Claude Code, Codex, Anthropic SDK integrations, and other MCP clients.

**mempalace limitations**
- **Larger cognitive + token footprint.** 29 tools × schemas in Claude's context is a real cost, especially on smaller models; simple use cases pay for features they don't use.
- **Storage grows fast.** Verbatim preservation means one long conversation = many drawers. On a laptop with years of sessions this adds up meaningfully.
- **Ontology tax.** Every write implicitly picks a wing/room/hall; model spends attention on that at every store call.
- **No dedup on write.** Near-identical reflections accumulate unless explicitly pruned; a separate `check_duplicate` tool exists but requires the caller to use it.

### When either is fine

If you're getting started with persistent memory for Claude Code and don't yet know which features matter: **start with johnny-five**, because the minimal surface gets you to "it works" fastest. If you find yourself wanting verbatim recall, LLM rerank, or a knowledge graph, mempalace is the natural next step — and the mental model carries over because both use semantic similarity + keyword boost as their core retrieval.

Neither is the wrong answer. They're products of different hypotheses about what costs most — schema overhead versus information loss — and both are right about their own hypothesis.

## Configuration

All settings are configurable via `MEMORY_*` environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMORY_DB_PATH` | `~/.claude/memory.db` | SQLite database path |
| `MEMORY_MODEL_NAME` | `all-MiniLM-L6-v2` | Embedding model (384-dim) |
| `MEMORY_EMBEDDING_DIM` | `384` | Vector dimensionality (must match model) |
| `MEMORY_TOP_K` | `15` | Default search result count |
| `MEMORY_DEDUP_THRESHOLD` | `0.15` | Cosine distance for near-duplicate detection |
| `MEMORY_MERGE_MAX_CHARS` | `4000` | Size limit for a merged memory; past it the oldest merged additions are dropped |
| `MEMORY_ALPHA` | `0.45` | Semantic similarity weight |
| `MEMORY_BETA` | `0.20` | Recency weight |
| `MEMORY_GAMMA` | `0.10` | Frequency weight |
| `MEMORY_DELTA` | `0.25` | Importance weight |
| `MEMORY_KAPPA` | `0.30` | Lexical-overlap (keyword boost) weight |
| `MEMORY_SEARCH_PRIOR_SCALE` | `0.2` | `memory_search` only: the share of `BETA`, `GAMMA` and `DELTA` to keep, from 0 to 1. The rest goes to `ALPHA` and `KAPPA`. `1` ranks a search with the weights as configured |
| `MEMORY_DECAY_RATE` | `0.995` | Daily importance decay multiplier (aging) |
| `MEMORY_RECENCY_DECAY` | `0.01` | Retrieval-time recency decay rate (per-day). `0.01` ≈ 69-day half-life; `0.002` ≈ 1-year half-life; `0.0` disables recency-based decay |
| `MEMORY_HOT_ACCESS_THRESHOLD` | `3` | Min accesses in 30 days to stay in hot tier |
| `MEMORY_WARM_DAYS` | `30` | Days without access before warm demotion |
| `MEMORY_COLD_DAYS` | `180` | Days without access before cold demotion |
| `MEMORY_COLD_IMPORTANCE_THRESHOLD` | `3.0` | Max importance for cold demotion |
| `MEMORY_AUTO_CONSOLIDATE_ENABLED` | `false` | When true, the server runs aging + consolidation automatically on an interval |
| `MEMORY_AUTO_CONSOLIDATE_INTERVAL_HOURS` | `168` | Hours between auto-consolidation runs (default = weekly) |
| `MEMORY_SERVER_PORT` | `8787` | SSE transport port |

### Claude Code client settings

Separate from the server-side `MEMORY_*` variables, one **client-side** Claude Code
setting matters for keeping johnny-five as the single source of truth: set
`"autoMemoryEnabled": false` in `~/.claude/settings.json` to disable Claude Code's
native auto-memory (see [Quick Start step 4](#4-disable-claude-codes-built-in-memory-recommended)).
Otherwise memories split across two stores.

### Tuning for long retention (years-scale)

Johnny-five defaults are tuned for months-scale active memory. For multi-year retention, raise the demotion thresholds, slow the decays, and pin anything you never want to lose:

Add the desired `MEMORY_*` values to the `environment` block of the canonical Compose service, then apply them with `docker compose up -d`. Do not create a parallel container against the active volume.

Three complementary mechanisms make long retention work:

- **`recency_decay=0.002`** stretches the retrieval-layer recency half-life from ~69 days to ~347 days, so year-old memories still compete fairly with fresh ones in search results.
- **`warm_days=180, cold_days=730`** keep memories in warm tier for six months instead of one, and cold for two years instead of six months. Together with a lower `cold_importance_threshold=1.0`, only truly low-value stale memories ever get archived.
- **`auto_consolidate_enabled=true`** runs aging + consolidation every 168 h (weekly). Cold-tier clusters get summarised and the originals archived, keeping the DB size manageable even with 5+ years of accumulated memories.

### The `forever-keep` tag (pinning)

Add `forever-keep` to a memory's `tags` list and it becomes immortal:

- Importance decay skips it (tier + score preserved across aging cycles).
- Tier transitions skip it (never demoted to warm/cold/archived; also never auto-promoted to hot — it stays wherever you put it).
- Consolidation skips it (never merged into a summary, never archived as an isolated low-value memory).

Use it for core user preferences, critical workflow rules, or any knowledge the memory system must not discard regardless of access patterns.

```json
{
  "content": "User prefers Postgres over Mongo; rationale in RFC-042.",
  "type": "user",
  "tags": ["forever-keep", "preferences", "database"],
  "importance": 9
}
```

The tag is a regular string — no schema changes, no reserved enum. Adding or removing it at any time via `memory_update` changes the memory's pinning status on the next aging cycle.

## Alternative Transports

The service on port `8787` serves **both** MCP wire transports from one process
against one database. Nothing has to choose at startup, and both can be in use
simultaneously — the MCP specification explicitly sanctions hosting them together for
backwards compatibility.

| Endpoint | Transport | Use it when |
|---|---|---|
| `http://localhost:8787/mcp` | Streamable HTTP | Default for anything new — the current MCP standard. |
| `http://localhost:8787/sse/` | HTTP+SSE (deprecated) | Your client predates Streamable HTTP: Claude Code's `{"type": "sse"}` config, the Codex supergateway bridge. |

### Streamable HTTP (`/mcp`)

One endpoint, no separate message URL — the session travels in an `Mcp-Session-Id`
header instead of a second path. Both `/mcp` and `/mcp/` resolve directly, with no
redirect to trip over.

This transport runs **stateless**: a fresh transport per request, torn down once the
response is sent. All nine tools are plain request/response, with no server-initiated
notifications or streams to resume, so nothing is lost — and a daemon that fields a
connection from every session, routine, and hook never accumulates per-session state.

```bash
curl -sX POST http://localhost:8787/mcp \
  -H 'content-type: application/json' \
  -H 'accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

### HTTP+SSE (`/sse/`) — deprecated, still fully supported

Two endpoints: the client opens a stream on `/sse/`, and the server replies with the
`/messages/` URL to POST to. The MCP spec deprecated this in its 2025-03-26 revision,
but it is not going anywhere here — every existing configuration keeps working
unchanged. See [Quick Start](#quick-start) for the client stanzas.

### stdio (single embedded process)

Single-process transport is suitable only for an isolated experiment with its own database path and no running shared SSE service. Never point an embedded process at the active `/data/memory.db`; this repository intentionally omits an active-volume launch recipe.

### Native Python (no Docker)

The `johnny-five` console script can serve both HTTP transports without Docker when it
uses an isolated database (`--transport sse` is accepted as an alias and behaves
identically — the deployed Compose command still passes it):

```bash
pip install -e .
MEMORY_DB_PATH=/isolated/path/memory.db johnny-five --transport http --port 8788
```

> The HTTP transports require Starlette ≥ 0.46 (declared as a direct dependency; also
> pulled in by FastAPI). The Docker image bundles a compatible version; on a bare
> `pip install`, don't pin Starlette below 0.46 or the SSE transport will break.

## Development

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run tests
pytest

# Run the whole suite in parallel, from any checkout or git worktree, with any Python
python tests/run_suite.py

# Run tests with coverage
pytest --cov=claude_memory
```

## Making It Reliable

> **Don't want to do this by hand?** Run [`/integrate`](.claude/commands/integrate.md)
> from a clone — it performs every step in this section (CLAUDE.md discipline snippet,
> hooks, MCP wiring, optional per-project setup, and disabling Claude's native memory)
> idempotently and then runs a verification suite. The manual steps below are the
> by-hand alternative.

Johnny-five works best when Claude knows to use it automatically. The `setup/` directory contains ready-to-use snippets.

**How far you adopt is a choice of tier** — full walkthrough and ready-to-copy hook
configs in **[docs/INTEGRATION.md](docs/INTEGRATION.md)**:

| Tier | What it adds | When it's enough |
|---|---|---|
| **1 — Advisory** | Prompt hooks that *nudge* recall at session start and a store-check before stop | Trying it out; single machine |
| **2 — Compaction survival** | Command-type `SessionStart` + `PreCompact` hooks that mechanically recall and persist session-state across context compaction | Long sessions that compact |
| **3 — Self-improvement loop** | `UserPromptSubmit` correction-search + `PostToolUse` failure-tracker | You want memory to compound from corrections |
| **4 — Enforced search-first** | `PreToolUse` pre-search + a command-type `Stop` hook that **blocks** finishing on heavy-edit-without-store or correction-without-search | You want the discipline mandatory, not optional |

The steps below describe Claude Code's Tier 1. Tiers 2–4 share the runtime-neutral scripts in [`setup/hooks/`](setup/hooks/). Claude Code wires them through [`/integrate`](.claude/commands/integrate.md); Codex uses `setup/scripts/install-codex.py` and command handlers only. Both install the scripts through `setup/scripts/deploy_hooks.py`, which also updates them.

### 1. Add to your CLAUDE.md

> **For the full discipline ruleset** (search-first loop, scoping invariants, importance scoring conventions, failure modes), use the comprehensive snippet in **[`docs/CLAUDE_MD_SNIPPETS.md`](docs/CLAUDE_MD_SNIPPETS.md)**. The `setup/CLAUDE.md.snippet` file referenced below is the lighter Tier-1 version — fine to start, but `CLAUDE_MD_SNIPPETS.md` is what makes johnny-five actually useful in practice.

Copy `setup/CLAUDE.md.snippet` into your global `~/.claude/CLAUDE.md` (applies to all projects) or a project-specific `CLAUDE.md`. This tells Claude when to store, search, and recall memories.

**Linux/macOS:**
```bash
cat setup/CLAUDE.md.snippet >> ~/.claude/CLAUDE.md
```

**Windows (PowerShell):**
```powershell
Get-Content setup\CLAUDE.md.snippet | Add-Content $env:USERPROFILE\.claude\CLAUDE.md
```

### 2. Add hooks for auto-recall and auto-save

Hooks make memory fully automatic — recall at session start, save learnings at session end. Merge `setup/hooks.json.snippet` into your Claude Code settings.

**Where to put hooks:**

- **Global** (all projects): `~/.claude/settings.json`
- **Project-specific**: `.claude/settings.json` in your repo

If you already have a `settings.json`, merge the `hooks` key. If not, copy the snippet as-is:

```bash
# Global (creates file if it doesn't exist)
cp setup/hooks.json.snippet ~/.claude/settings.json

# Or for a specific project
cp setup/hooks.json.snippet /path/to/project/.claude/settings.json
```

> **How it works:** The Tier-1 `SessionStart` hook *prompts* Claude to call `memory_recall`; the enforced path (Tier 2+) instead uses a command-type `session-start-recall.sh` that calls it mechanically. The Tier-1 `Stop` hook prompts a store-check — but note the enforced snippet **omits** a prompt-type `Stop` hook (prompt-type Stop hooks can't reach MCP tools, since the server is shut down at stop time) and uses a command-type `Stop` enforcer instead (see [docs/INTEGRATION.md](docs/INTEGRATION.md)). All hooks are silent no-ops if the johnny-five server isn't connected.

### 3. Add MCP config to your project

Use the client-specific project MCP file in the [integration matrix](#3-connect-your-client). Each project that should use memory needs the appropriate entry.

### 4. Verify it works

Start a fresh Claude Code session or Codex task in your project and ask:

```
Use memory_stats to check if johnny-five is connected
```

You should see `{"by_type": {}, "by_tier": {}, "total": 0}` for a fresh database.

## Concurrent Sessions

The recommended SSE setup ([Quick Start](#quick-start)) handles this out of the box:
one server on port `8787` serves concurrent Claude Code sessions, Codex tasks, git worktrees, and desktop sessions against the same database. Point each client-specific project configuration at `http://localhost:8787/sse/` and keep only one canonical container.

## Backup & Restore

> The full operations runbook — including JSON export/import, scheduled backups, encryption, and disaster recovery — lives in **[`docs/BACKUP_AND_RESTORE.md`](docs/BACKUP_AND_RESTORE.md)**. Scheduled-backup examples for cron / systemd / launchd / Task Scheduler: **[`setup/cron/README.md`](setup/cron/README.md)**. The recipes below are the quick-reference subset.

The SQLite database lives in a Docker named volume (`johnny-five-data`).

### Create a backup

```bash
./setup/scripts/backup-volume.sh                   # writes to ./j5-backups/
./setup/scripts/backup-volume.sh ~/j5-backups      # custom target
```

### Restore from backup

```bash
./setup/scripts/restore-volume.sh j5-backups/j5-volume-20260428-103045.tar.gz
```

It asks before it replaces what is in the volume. If the container is running, the script stops it and starts it again.

### Migrate to a new machine

1. Create a backup (above)
2. On the new machine: `docker build -t johnny-five:latest .`
3. `docker volume create johnny-five-data`
4. Restore the backup into the new volume
5. Configure the client-specific MCP file and hooks from the [integration matrix](#3-connect-your-client)

## Troubleshooting

### MCP tools not available / "server not connected"

- Verify Docker is running: `docker info`
- Check container status: `docker ps -a --filter name=johnny-five`
- Check logs: `docker logs johnny-five --tail 20`
- If the container is unhealthy: inspect it and its logs before restarting only the existing canonical Compose service

### Docker not running when the client starts

MCP connections are established at task/session init. If Docker is unavailable then, the client may not retry. Restore the canonical service, then start a fresh task/session.

### SSE: client can't connect / redirect loop / 404 on `/messages/`

- **Use the trailing slash** in the client MCP URL: `http://localhost:8787/sse/`. A
  bare `/sse` 307-redirects to `/sse/`, and most SSE clients don't follow redirects on
  streaming GETs.
- **`docker compose up -d` → "external volume not found"** — run
  `docker volume create johnny-five-data` first. The compose file declares the volume
  `external` so it is never auto-created or accidentally clobbered.
- **ECONNRESET, or `curl: (52) Empty reply from server`, from the host while the server
  answers inside the container** (Windows, Docker Desktop) — the host port forward points
  at an old container address. Docker Desktop's engine can crash and restart itself, and
  the forwards are not refreshed after that. The compose file pins the server at
  `10.250.2.10` so a stale forward still reaches it (#56). On a container created before
  the pin, `docker compose restart johnny-five` makes a fresh forward. Changing the
  network's subnet needs the network recreated: stop the stacks that join it
  (hermes, n8n), `docker compose down && docker compose up -d` here, then start them again.
- **`TypeError: 'NoneType' object is not callable`, or a 404 on `/messages/`** — you're
  on a build that predates the Mount-based SSE fix. Rebuild from latest. SSE requires
  Starlette ≥ 0.46. A `POST /messages/?session_id=...`
  returning **400** (not 404) is expected — the route is present.

### Multiple sessions fail to connect

Confirm all clients use the canonical SSE endpoint and `docker ps -a` shows only the container named `johnny-five`. Do not start another process against the shared database.

### Windows Git Bash: path mangling

Git Bash translates `/data/...` to `C:/Program Files/Git/data/...` in `docker exec` commands. Use double-slash (`//data/`) when running manual commands:

```bash
docker exec johnny-five ls -la //data/memory.db
```

Client MCP configuration is unaffected because the command runs inside the container's shell.

## Architecture

```
src/claude_memory/
├── server.py              # MCP server entrypoint (stdio + SSE)
├── config.py              # Pydantic settings (MEMORY_* env vars)
├── db/
│   ├── connection.py      # SQLite connection (WAL, sqlite-vec, pragmas)
│   ├── schema.py          # DDL: memories table, FTS5, vec0, pieces, indexes
│   └── queries.py         # Typed CRUD, FTS search, vector search
├── embeddings/
│   └── encoder.py         # Thread-safe sentence-transformers wrapper
├── retrieval/
│   ├── scorer.py          # 5-signal weighted scoring
│   ├── reranker.py        # Candidate merging + tier-aware filtering
│   └── search.py          # Full retrieval pipeline orchestrator
├── lifecycle/
│   ├── dedup.py           # Near-duplicate detection + merge-on-store
│   ├── aging.py           # Importance decay + tier transitions
│   ├── indexing.py        # Pieces for memories that have none yet
│   └── consolidation.py   # Cold memory clustering + summarization
├── mcp/
│   ├── tools.py           # MCP tool implementations
│   └── resources.py       # MCP resource endpoints
└── api/
    └── routes.py          # FastAPI REST mirror of MCP tools
```

## License

MIT
