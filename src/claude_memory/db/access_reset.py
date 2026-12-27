"""One-time reset of the stored read counts, and the way back (issue #61).

Until #61 every memory a hook listed was counted as used, so ``access_count``
and ``last_accessed`` said what had been listed, not what anybody had asked for,
and they kept the same memories at the top. This command clears both once:
``access_count`` becomes 0 and ``last_accessed`` becomes ``created_at``.

    python -m claude_memory.db.access_reset                          # show, change nothing
    python -m claude_memory.db.access_reset --apply                  # copy, then reset
    python -m claude_memory.db.access_reset --restore COPY           # show, change nothing
    python -m claude_memory.db.access_reset --restore COPY --apply   # put the values back

``--apply`` first saves a complete copy of the database beside it. That one file
is both the backup and the place the old values are restored from. The copy is
made and checked while this command holds the write lock, so a memory the
running server reads meanwhile is counted after the reset, never lost between
the two. The server can stay up.

Deploy the hooks that read with ``record_access=False`` first. With the old ones
the counts fill up again from the next session start.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from claude_memory.config import get_settings

# Longer than the server's own 5 s: it only has to wait for one of its writes.
_WAIT_FOR_LOCK_SECONDS: float = 30.0

_AGEING_WARNING: str = """\
WARNING: do not run the memory_aging tool after the reset (issue #78).
  With the read counts at 0, one run lowers nearly every rating and takes
  every memory out of `hot`, except those tagged forever-keep. It can archive
  old ones with a low rating, which search then no longer finds, and each
  further run brings the rest closer to that. --restore does not undo any of
  it: it puts read counts back, not tiers or ratings. Remove any instruction
  that tells a model to call memory_aging before you reset."""

_NEEDS_RESET: str = "access_count IS NOT 0 OR last_accessed IS NOT created_at"

# Rows of `memories` whose two values differ from the ones in the copy.
_DIFFERS_FROM_COPY: str = """\
EXISTS (
    SELECT 1 FROM copy.memories AS old
    WHERE old.id = main.memories.id
      AND (old.access_count IS NOT main.memories.access_count
           OR old.last_accessed IS NOT main.memories.last_accessed)
)"""


def _open(path: Path, *, write: bool) -> sqlite3.Connection:
    """Open an existing database; a missing one is an error, never created.

    Plain sqlite3, not ``get_connection``: that one creates tables, and a run
    without ``--apply`` must not be able to change anything. SQLite itself may
    still leave its -wal and -shm files beside a database nobody has open.
    """
    return sqlite3.connect(
        f"{path.absolute().as_uri()}?mode={'rw' if write else 'ro'}",
        uri=True,
        timeout=_WAIT_FOR_LOCK_SECONDS,
        isolation_level=None,  # BEGIN and COMMIT are written out below
    )


def _count(conn: sqlite3.Connection, where: str = "1") -> int:
    return conn.execute(f"SELECT COUNT(*) FROM memories WHERE {where}").fetchone()[0]  # noqa: S608 - constants of this module


def _read_values(conn: sqlite3.Connection) -> list[tuple[str, int, str]]:
    return conn.execute(
        "SELECT id, access_count, last_accessed FROM memories ORDER BY id"
    ).fetchall()


def _copy_path(db_path: Path) -> Path:
    stamp: str = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return db_path.with_name(f"{db_path.name}.before-access-reset-{stamp}")


def _save_copy(db_path: Path, copy: Path) -> None:
    """Write a complete copy of the database to the empty file *copy*."""
    # A connection of its own: SQLite refuses to copy from one that holds the
    # write lock, which is what the caller's does.
    with closing(_open(db_path, write=False)) as source, closing(_open(copy, write=True)) as target:
        source.backup(target)
        # Without this the copy is in WAL mode too, and opening it leaves two
        # more files beside it.
        target.execute("PRAGMA journal_mode=DELETE")


def reset(db_path: Path, *, apply: bool) -> None:
    """Show what a reset would change; with *apply*, copy the database and do it."""
    with closing(_open(db_path, write=apply)) as conn:
        if apply:
            conn.execute("BEGIN IMMEDIATE")  # nobody else writes from here on
        affected: int = _count(conn, _NEEDS_RESET)
        print(f"[access-reset] {affected} of {_count(conn)} memories have a read count or a read date to clear.")
        if affected and apply:
            copy: Path = _copy_path(db_path)
            # Owner-only before any text is in it (issue #85). SQLite gives the
            # -journal and -wal files it makes beside a database that one's mode.
            copy.touch(mode=0o600, exist_ok=False)
            try:
                _save_copy(db_path, copy)
                with closing(_open(copy, write=False)) as saved:
                    if _read_values(saved) != _read_values(conn):
                        raise sqlite3.DatabaseError("the copy does not match the database")
            except BaseException:
                copy.unlink()  # half a copy must not look like one to restore from
                raise
            print(f"[access-reset] Saved and checked a complete copy: {copy}")
            conn.execute(
                f"UPDATE memories SET access_count = 0, last_accessed = created_at WHERE {_NEEDS_RESET}"  # noqa: S608 - constant of this module
            )
            conn.execute("COMMIT")
            print(f"[access-reset] Reset {affected} memories. To put the values back:")
            print(f"  python -m claude_memory.db.access_reset --db-path {db_path} --restore {copy} --apply")
        elif affected:
            print("[access-reset] Nothing was changed. Add --apply to save a copy and reset them.")
        else:
            print("[access-reset] Nothing to do.")
    print(_AGEING_WARNING)


def restore(db_path: Path, copy: Path, *, apply: bool) -> None:
    """Show what a restore would change; with *apply*, put both values back.

    Only memories that are in both files are touched, and only the two values.
    """
    with closing(_open(copy, write=False)) as saved:
        saved_count: int = _count(saved)
    with closing(_open(db_path, write=apply)) as conn:
        conn.execute("ATTACH DATABASE ? AS copy", (f"{copy.absolute().as_uri()}?mode=ro",))
        if apply:
            conn.execute("BEGIN IMMEDIATE")
        affected: int = _count(conn, _DIFFERS_FROM_COPY)
        used_since: int = _count(conn, f"access_count > 0 AND {_DIFFERS_FROM_COPY}")
        print(f"[access-reset] The copy holds {saved_count} memories, the database {_count(conn)}.")
        print(
            f"[access-reset] {affected} of {saved_count} differ from the copy, "
            f"{used_since} of them used since the reset. Restoring drops those later reads."
        )
        if affected and apply:
            conn.execute(
                "UPDATE main.memories SET (access_count, last_accessed) = "
                "(SELECT old.access_count, old.last_accessed FROM copy.memories AS old "
                f"WHERE old.id = main.memories.id) WHERE {_DIFFERS_FROM_COPY}"  # noqa: S608 - constant of this module
            )
            conn.execute("COMMIT")
            print(f"[access-reset] Restored {affected} memories.")
        elif affected:
            print("[access-reset] Nothing was changed. Add --apply to restore them.")
        else:
            print("[access-reset] Nothing to do.")


def main(argv: list[str] | None = None) -> int:
    """Console entry point. Changes memories only with ``--apply``."""
    parser = argparse.ArgumentParser(
        prog="python -m claude_memory.db.access_reset",
        description="Clear the read counts of every memory once, or restore them (issue #61).",
    )
    parser.add_argument(
        "--db-path", type=Path, default=None,
        help="Database file (default: MEMORY_DB_PATH / config).",
    )
    parser.add_argument(
        "--restore", type=Path, default=None, metavar="COPY",
        help="Put back the values from the copy that --apply saved.",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Do it. Without it the command only shows what it would do.",
    )
    args = parser.parse_args(argv)
    db_path: Path = args.db_path or get_settings().resolve_db_path()
    print(f"[access-reset] Database: {db_path}")
    try:
        if args.restore is None:
            reset(db_path, apply=args.apply)
        else:
            restore(db_path, args.restore, apply=args.apply)
    except (OSError, sqlite3.Error) as error:
        # Not "nothing changed": printing the result can fail after the commit.
        sys.exit(f"[access-reset] Stopped: {error}. Run it without --apply to see the state of the database.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
