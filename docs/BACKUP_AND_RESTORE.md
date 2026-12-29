# Backup & Restore

Operations runbook for backing up and restoring johnny-five memories. Three modes, ordered by recommended use:

1. **Volume snapshot** — fastest, captures everything (the DB and the files beside it).
2. **Export / import** — portable across schema versions, machine-readable.
3. **Scheduled** — automate either of the above with cron / Task Scheduler / launchd.

A **disaster recovery** section at the end covers "I lost the volume" recovery from a tarball.

---

## Mode 1: Volume snapshot (recommended)

The Docker named volume `johnny-five-data` contains everything: the SQLite DB and the files beside it. The script saves all of it in one `tar.gz`.

### Create a snapshot

`setup/scripts/backup-volume.sh`:

```bash
./setup/scripts/backup-volume.sh                   # writes to ./j5-backups/
./setup/scripts/backup-volume.sh /custom/path      # writes to /custom/path
```

While the server runs, its container writes the archive (`setup/scripts/volume-snapshot.py`). SQLite's own backup makes the copy of the database, so it is safe to run while Claude Code is connected. When the server is stopped, the script runs `tar` in a small container instead. Do not run `tar` or `cp` on the volume yourself while the server runs: a write in between can damage the copy, and you only see that at the restore.

Snapshots from before this rule (issue #88) can be damaged. To test one:

```bash
folder="$(mktemp -d)"
tar xzf j5-backups/j5-volume-20260428-103045.tar.gz -C "$folder"
(cd "$folder" && python -c "import sqlite3; print(sqlite3.connect('memory.db').execute('PRAGMA integrity_check').fetchone()[0])")   # ok
rm -r "$folder"
```

A snapshot holds the text of every memory, so on Linux and macOS only the account that runs the script can read it. On Windows it gets the permissions of its folder. On Linux, snapshots from before this rule usually belong to root, and every account can read them; take those over with `sudo chown "$USER" j5-backups/*.tar.gz && chmod 600 j5-backups/*.tar.gz`.

### Restore from snapshot

`setup/scripts/restore-volume.sh`:

```bash
./setup/scripts/restore-volume.sh j5-backups/j5-volume-20260428-103045.tar.gz
```

What it does:

1. Reads the whole snapshot once. If that fails, it stops and changes nothing.
2. Stops the johnny-five container if running.
3. Wipes the existing volume contents.
4. Extracts the tarball into the volume.
5. Starts the container again if it was running.

The script asks for confirmation before wiping — pass `-y` to skip the prompt for unattended use.

### Trade-offs

| | Volume snapshot |
|---|---|
| Speed | <1s for typical sizes (single tar, no DB walk) |
| Size | ~1KB per memory + WAL overhead. 1000 memories ≈ 1MB |
| Portability | Same OS family; tar.gz is universal but volume contents are SQLite-specific |
| Schema-version safe? | Yes — restored byte-for-byte |
| Live-safe? | Yes (SQLite's own backup) |
| Best for | Routine backups, before image upgrades, pre-experiment safety nets |

---

## Mode 2: Export / import (JSON)

For migrating to a new machine, sharing memories between users, or surviving a major schema change. Trades some metadata fidelity (FTS index state) for human-readable, version-stable JSON.

### Export

`setup/scripts/memory-export.py`:

```bash
python setup/scripts/memory-export.py > j5-export-$(date +%Y%m%d).json
python setup/scripts/memory-export.py --project-dir /path/to/project > project-only.json
python setup/scripts/memory-export.py --tier hot --tier warm > active-only.json
```

Your shell makes these files, with its default permissions. On a computer that others use too, run `umask 077` first, so that only you can read them.

What gets exported (per memory):

```json
{
  "id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
  "content": "User prefers Postgres over Mongo",
  "summary": null,
  "type": "user",
  "tags": ["preferences", "database", "forever-keep"],
  "importance": 9.0,
  "tier": "hot",
  "project_dir": "/path/to/project",
  "created_at": "2026-04-28T10:30:45Z",
  "updated_at": "2026-04-28T10:30:45Z",
  "last_accessed": "2026-04-28T11:00:00Z",
  "access_count": 3,
  "source_session": "session-abc123",
  "supersedes": null,
  "consolidated_from": [],
  "metadata": {}
}
```

Embeddings are **not** included — they're rebuilt on import (deterministic given the same model). Keeps export size small and avoids embedding-format coupling.

### Import

`setup/scripts/memory-import.py`:

```bash
python setup/scripts/memory-import.py < j5-export-20260428.json
python setup/scripts/memory-import.py --merge < shared-team-memories.json
python setup/scripts/memory-import.py --dry-run < j5-export-20260428.json
```

Modes:

- **default**: insert with original IDs. Fails fast if any ID already exists. Use for restoring to a fresh DB.
- **`--merge`**: insert if ID not present; update if present (preserves access counts and timestamps from the import). Use for combining two DBs.
- **`--dry-run`**: print what would be done, change nothing.

After import, embeddings are regenerated automatically. Allow ~30 seconds for first batch (model load); subsequent batches are <1s per 100 memories.

### Trade-offs

| | Export / import |
|---|---|
| Speed | Seconds for export; minutes for import (re-embedding) |
| Size | ~500 bytes per memory (JSON, no embeddings) |
| Portability | Universal — JSON is portable to any system |
| Schema-version safe? | Yes — import script tolerates added fields, ignores removed ones |
| Live-safe? | Yes — read-only DB query for export |
| Best for | New machine, sharing memories, major version upgrades |

---

## Mode 3: Scheduled backups

Automate Mode 1 (volume snapshot) on a recurring schedule. See `setup/cron/README.md` for platform-specific examples; the gist:

### Linux / macOS (cron)

```cron
# Weekly Sunday 3am
0 3 * * 0 /path/to/johnny-five/setup/scripts/backup-volume.sh ~/j5-backups/weekly
```

Nothing deletes old snapshots by itself. The cron guide has a short rotation script that you can copy.

### Windows (Task Scheduler)

PowerShell wrapper that calls the bash script via Git Bash or WSL — see `setup/cron/README.md`.

### macOS (launchd)

A `.plist` file under `~/Library/LaunchAgents/` invoking the same script — also in `setup/cron/README.md`.

### What to back up where

| Backup target | Pros | Cons |
|---|---|---|
| Local disk | Fast, no auth, no quota | Lost if disk dies |
| External drive | Survives disk failure | Requires drive to be plugged in |
| Cloud-synced folder (Dropbox, iCloud Drive, OneDrive) | Off-site, automatic | Cloud provider sees your memories — encrypt first if sensitive |
| S3 / GCS / Azure | Off-site, durable, queryable | Auth setup, egress costs (rarely matter for small DBs) |

Most users: weekly local snapshot + monthly off-site copy is plenty. The DB is small; durability is cheap.

### Encryption

If the contents matter (you've been storing secrets — which you shouldn't but it happens), encrypt the tarball before it leaves the machine:

```bash
./setup/scripts/backup-volume.sh && \
  gpg --symmetric --cipher-algo AES256 j5-backups/j5-volume-*.tar.gz && \
  rm j5-backups/j5-volume-*.tar.gz   # remove unencrypted original
```

Restore: `gpg --decrypt < file.tar.gz.gpg > file.tar.gz` then run `restore-volume.sh`.

---

## Disaster recovery

### Scenario: container is gone, volume is gone, but you have a tarball

```bash
# 1. Rebuild the image (from a fresh clone of johnny-five repo)
git clone https://github.com/coreConvention/johnny-five.git
cd johnny-five
docker build -t johnny-five:latest .

# 2. Create the named volume
docker volume create johnny-five-data

# 3. Restore the tarball into it
./setup/scripts/restore-volume.sh /path/to/j5-volume-20260428.tar.gz

# 4. Start the one canonical SSE service, then verify
docker compose up -d
docker exec johnny-five python -c "
import asyncio
from claude_memory.mcp.tools import tool_memory_stats
print(asyncio.run(tool_memory_stats()))
"
# Expect: { "total": <expected count>, ... }
```

### Scenario: you have a JSON export but no tarball

```bash
# 1. Build image, create volume, run the canonical SSE service
docker build -t johnny-five:latest .
docker volume create johnny-five-data
docker compose up -d

# 2. Wait for first start (model download if not pre-cached)
sleep 30

# 3. Import
python setup/scripts/memory-import.py < j5-export-20260428.json

# 4. Verify
python setup/scripts/memory-export.py > restored-export.json
python -c "import json; print(len(json.load(open('restored-export.json', encoding='utf-8'))))"
# Expect: <count from original export>
```

### Scenario: container is fine, but you accidentally `memory_forget`-ed something important

If the memory was archived (soft-deleted, `archive=true`):

```bash
# Promote it back from archived tier
docker exec johnny-five python -c "
import sqlite3
conn = sqlite3.connect('/data/memory.db')
conn.execute(\"UPDATE memories SET tier = 'hot' WHERE id = ?\", ('01ARZ3...YOUR-ID...',))
conn.commit()
"
```

If the memory was permanently deleted (`archive=false`):

You need a backup. This is the case the volume snapshot was made for.

---

## Resetting the read counts (once)

Hooks used to count every memory they listed as used, so in an older database `access_count` and `last_accessed` mostly say what was listed. One command clears them: the count becomes 0 and `last_accessed` becomes `created_at`. Nothing else changes.

First update the container and the hooks, or the old hooks fill the counts up again. Then:

```bash
docker exec johnny-five python -m claude_memory.db.access_reset            # shows what would change
docker exec johnny-five python -m claude_memory.db.access_reset --apply    # saves a copy, then resets
```

`--apply` saves a complete copy of the database beside it, `/data/memory.db.before-access-reset-<UTC time>`, and prints the command that puts both values back from that copy:

```bash
MSYS_NO_PATHCONV=1 docker exec johnny-five python -m claude_memory.db.access_reset \
  --restore /data/memory.db.before-access-reset-<UTC time> --apply
```

A restore returns the two values exactly and drops the reads counted since. Memories stored after the reset are left alone. On Linux and macOS only the account that made the copy can read it, so restore with the same one; on Windows it gets the permissions of its folder. `MSYS_NO_PATHCONV=1` is only for Git Bash, which would rewrite the path.

**Do not run `memory_aging` after a reset** ([#78](https://github.com/coreConvention/johnny-five/issues/78)). With every count at 0, one run lowers nearly every rating and takes every memory out of `hot`, except those tagged `forever-keep`. It can archive old ones with a low rating, which search then no longer finds, and each further run brings the rest closer to that. The restore above does not undo any of it: it puts read counts back, not tiers or ratings.

---

## Verification after any restore

Always verify a restore worked before assuming the data is back:

```bash
# 1. Container is running
docker ps --filter name=johnny-five

# 2. DB is queryable
docker exec johnny-five python -c "
import asyncio
from claude_memory.mcp.tools import tool_memory_stats
print(asyncio.run(tool_memory_stats()))
"

# 3. Embeddings are intact (search works)
docker exec johnny-five python -c "
import asyncio
from claude_memory.mcp.tools import tool_memory_search
print(asyncio.run(tool_memory_search(query='test', top_k=3)))
"

# 4. Restart Claude Code so the MCP server reconnects, then run memory_stats from inside Claude
```

If any step fails, the restore is incomplete. Don't trust silent success.

---

## What's NOT backed up by these scripts

- `~/.claude/CLAUDE.md` (your global instructions) — backup separately
- `~/.claude/hooks/` — the hooks come from the J5 repo: clone it and run `python setup/scripts/deploy_hooks.py --deploy --profile claude --add all`. Back up your own `*.local.json` files there separately
- `~/.claude/settings.json` — backup separately; small file, easy to git
- Per-project `.claude/memory/lessons.md` if you use file-based backup of lessons — this lives in your project repo and should be tracked there

The volume snapshot covers **memories only**. Configuration is your responsibility.
