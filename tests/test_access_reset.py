"""The one-time reset of read counts, and the way back (issue #61).

Hooks counted every row they listed as used, so the stored counts say what was
listed, not what was wanted. ``claude_memory.db.access_reset`` clears them once.
These tests run the command on real database files: what it must never do is
lose the old values or touch anything else.
"""

from __future__ import annotations

import io
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from claude_memory.db import access_reset
from tests.conftest import _TEST_SCHEMA_SQL

_SRC = Path(__file__).parent.parent / "src"

# id, created_at, last_accessed, access_count, tier
_ROWS = [
    ("listed", "2026-04-28T16:34:31.887356+00:00", "2026-12-27T05:04:37.737835+00:00", 9467, "hot"),
    ("read-once", "2026-11-21T09:00:00.000001+00:00", "2026-11-30T10:00:00.000002+00:00", 1, "warm"),
    ("archived", "2026-05-01T00:00:00.000003+00:00", "2026-05-09T00:00:00.000004+00:00", 12, "archived"),
    ("never-read", "2026-12-01T00:00:00.000005+00:00", "2026-12-01T00:00:00.000005+00:00", 0, "hot"),
]


def _insert(conn: sqlite3.Connection, row: tuple[str, str, str, int, str]) -> None:
    memory_id, created, accessed, count, tier = row
    conn.execute(
        "INSERT INTO memories (id, content, type, created_at, updated_at, "
        "last_accessed, access_count, importance, tier) "
        "VALUES (?, ?, 'lesson', ?, '2026-09-11T20:54:07.341359+00:00', ?, ?, 8.9, ?)",
        (memory_id, f"text of {memory_id}", created, accessed, count, tier),
    )


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    """A database file in WAL mode, like the server's, with four memories."""
    path = tmp_path / "memory.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_TEST_SCHEMA_SQL)
    for row in _ROWS:
        _insert(conn, row)
    conn.commit()
    conn.close()
    return path


def _table(path: Path) -> dict[str, dict]:
    """Every column of every memory, by id."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return {r["id"]: dict(r) for r in conn.execute("SELECT * FROM memories")}
    finally:
        conn.close()


def _change(path: Path, sql: str, *args: object) -> None:
    conn = sqlite3.connect(path)
    conn.execute(sql, args)
    conn.commit()
    conn.close()


def _run(db: Path, *args: str) -> int:
    return access_reset.main(["--db-path", str(db), *args])


def _copies(db: Path) -> list[Path]:
    return sorted(p for p in db.parent.iterdir() if p.name.startswith("memory.db.before-"))


# ---------------------------------------------------------------------------
# Reset
# ---------------------------------------------------------------------------


def test_without_apply_nothing_changes(db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = _table(db)

    assert _run(db) == 0

    assert _table(db) == before
    assert _copies(db) == []
    out = capsys.readouterr().out
    assert "3 of 4" in out  # the never-read one already has the values a reset gives
    assert "--apply" in out


def test_reset_clears_both_values_on_every_memory(db: Path) -> None:
    assert _run(db, "--apply") == 0

    after = _table(db)
    assert len(after) == len(_ROWS)
    for row in after.values():
        assert row["access_count"] == 0
        assert row["last_accessed"] == row["created_at"]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no mode bits")
def test_only_the_owner_can_read_the_copy(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy holds every memory's text, so it must not be easier to read than the database (issue #85)."""
    db.chmod(0o600)
    before = _table(db)
    modes: list[int] = []
    save = access_reset._save_copy

    def note_the_mode(db_path: Path, copy: Path) -> None:
        modes.append(stat.S_IMODE(copy.stat().st_mode))  # still empty here
        save(db_path, copy)
        modes.append(stat.S_IMODE(copy.stat().st_mode))

    monkeypatch.setattr(access_reset, "_save_copy", note_the_mode)
    umask = os.umask(0)  # the most open default there is: a new file gets 666
    try:
        assert _run(db, "--apply") == 0
    finally:
        os.umask(umask)

    assert [oct(mode) for mode in modes] == ["0o600", "0o600"]
    [copy] = _copies(db)
    assert _run(db, "--restore", str(copy), "--apply") == 0
    assert _table(db) == before


def test_reset_changes_nothing_else(db: Path) -> None:
    before = _table(db)

    _run(db, "--apply")

    changed = {"access_count", "last_accessed"}
    for memory_id, row in _table(db).items():
        rest = {k: v for k, v in row.items() if k not in changed}
        assert rest == {k: v for k, v in before[memory_id].items() if k not in changed}


def test_reset_first_saves_a_complete_copy(db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = _table(db)

    _run(db, "--apply")

    [copy] = _copies(db)
    assert str(copy) in capsys.readouterr().out
    # One file is the whole copy: it can be moved without a -wal beside it.
    assert not list(db.parent.glob(f"{copy.name}-*"))
    assert _table(copy) == before


def test_no_reset_when_the_copy_is_not_right(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = _table(db)
    save = access_reset._save_copy

    def save_a_wrong_one(source: Path, copy: Path) -> None:
        save(source, copy)
        _change(copy, "DELETE FROM memories WHERE id = 'archived'")

    monkeypatch.setattr(access_reset, "_save_copy", save_a_wrong_one)

    with pytest.raises(SystemExit):
        _run(db, "--apply")

    assert _table(db) == before
    # A leftover would look like a copy that can be restored from.
    assert _copies(db) == []


def test_an_existing_file_is_never_overwritten(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = _table(db)
    taken = db.with_name("memory.db.before-taken")
    taken.write_text("someone else's file")
    monkeypatch.setattr(access_reset, "_copy_path", lambda _: taken)

    with pytest.raises(SystemExit):
        _run(db, "--apply")

    assert taken.read_text() == "someone else's file"
    assert _table(db) == before


def test_no_read_can_slip_between_the_copy_and_the_reset(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server keeps running. A read it counted in between would be in neither."""
    save = access_reset._save_copy
    refused: list[str] = []

    def save_while_the_server_counts_a_read(source: Path, copy: Path) -> None:
        save(source, copy)
        server = sqlite3.connect(source, timeout=0)
        try:
            server.execute("UPDATE memories SET access_count = access_count + 1")
        except sqlite3.OperationalError as error:
            refused.append(str(error))
        finally:
            server.close()

    monkeypatch.setattr(access_reset, "_save_copy", save_while_the_server_counts_a_read)

    assert _run(db, "--apply") == 0
    assert refused == ["database is locked"]


def test_a_failure_after_the_change_does_not_say_nothing_changed(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The output can break after the reset is committed, for example a closed pipe."""

    class ClosedPipe(io.StringIO):
        def write(self, text: str) -> int:
            if "To put the values back" in text:
                raise BrokenPipeError("closed")
            return super().write(text)

    monkeypatch.setattr(sys, "stdout", ClosedPipe())
    with pytest.raises(SystemExit) as stopped:
        _run(db, "--apply")

    assert all(row["access_count"] == 0 for row in _table(db).values())
    assert "unchanged" not in str(stopped.value)
    assert "without --apply" in str(stopped.value)  # how to see what the state is


def test_a_second_reset_with_no_reads_between_does_nothing(db: Path) -> None:
    _run(db, "--apply")
    copies = _copies(db)

    assert _run(db, "--apply") == 0

    assert _copies(db) == copies


@pytest.mark.parametrize("args", [(), ("--apply",)])
def test_reset_warns_about_the_ageing_tool(
    db: Path, args: tuple[str, ...], capsys: pytest.CaptureFixture[str],
) -> None:
    _run(db, *args)

    assert "memory_aging" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


def test_restore_returns_both_values_exactly(db: Path) -> None:
    before = _table(db)
    _run(db, "--apply")
    [copy] = _copies(db)

    assert _run(db, "--restore", str(copy), "--apply") == 0

    assert _table(db) == before


def test_restore_without_apply_changes_nothing(db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _run(db, "--apply")
    [copy] = _copies(db)
    after_reset = _table(db)
    capsys.readouterr()

    assert _run(db, "--restore", str(copy)) == 0

    assert _table(db) == after_reset
    out = capsys.readouterr().out
    assert "3 of 4" in out
    assert "--apply" in out


def test_restore_leaves_later_changes_alone(db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = _table(db)
    _run(db, "--apply")
    [copy] = _copies(db)
    conn = sqlite3.connect(db)
    _insert(conn, ("new", "2026-12-28T00:00:00+00:00", "2026-12-29T00:00:00+00:00", 2, "hot"))
    conn.execute("DELETE FROM memories WHERE id = 'archived'")
    conn.execute("UPDATE memories SET content = 'edited' WHERE id = 'read-once'")
    conn.execute(
        "UPDATE memories SET access_count = 5, last_accessed = '2026-12-30T00:00:00+00:00' "
        "WHERE id = 'never-read'"
    )
    conn.commit()
    conn.close()
    new = _table(db)["new"]
    capsys.readouterr()

    assert _run(db, "--restore", str(copy), "--apply") == 0

    after = _table(db)
    assert after["new"] == new
    assert "archived" not in after
    assert after["read-once"] == {**before["read-once"], "content": "edited"}
    assert after["never-read"] == before["never-read"]
    # The reads since the reset are lost, so the command says how many rows had any.
    assert "1 of them used since the reset" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Wrong paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("args", [(), ("--apply",)])
def test_a_missing_database_is_an_error_and_is_not_created(
    tmp_path: Path, args: tuple[str, ...],
) -> None:
    with pytest.raises(SystemExit):
        _run(tmp_path / "memory.db", *args)

    assert list(tmp_path.iterdir()) == []


def test_restore_refuses_a_file_that_is_not_a_copy(db: Path, tmp_path: Path) -> None:
    before = _table(db)
    other = tmp_path / "notes.txt"
    other.write_text("not a database, only text that is long enough to be read as one" * 20)

    for wrong in (other, tmp_path / "missing.db"):
        with pytest.raises(SystemExit):
            _run(db, "--restore", str(wrong), "--apply")

    assert _table(db) == before
    assert not (tmp_path / "missing.db").exists()


def test_the_command_uses_the_configured_database(db: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "claude_memory.db.access_reset"],
        env={**os.environ, "PYTHONPATH": str(_SRC), "MEMORY_DB_PATH": str(db)},
        capture_output=True, text=True, timeout=60, check=False,
    )

    assert result.returncode == 0, result.stderr
    assert str(db) in result.stdout
    assert "3 of 4" in result.stdout
