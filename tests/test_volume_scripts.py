"""The volume backup and restore scripts (issues #86 and #88).

The shell scripts run with a stand-in for docker. It notes every call and does
the part that matters here: it writes the snapshot to its output, or reads one
from its input. ``volume-snapshot.py``, which runs in the server's container,
runs here on real database files.
"""

from __future__ import annotations

import io
import os
import runpy
import sqlite3
import stat
import subprocess
import sys
import tarfile
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_hook_contracts import _bash_executable

_SCRIPTS = Path(__file__).parent.parent / "setup" / "scripts"
_SNAPSHOT: bytes = b"\x1f\x8b snapshot\r\n\x00\xff"

_DOCKER = r"""
docker() {
    printf '%s|%s\n' "${MSYS_NO_PATHCONV:-}" "$*" >> "$CALLS"
    case "$*" in
        "exec "*" python - /data"|*"tar czf -"*)
            [ "$1" = run ] || cat > "$SENT"
            ls -lA backups > "$DURING"
            [ "$BROKEN" = backup ] && { printf part; return 1; }
            cat "$SOURCE" ;;
        "run --rm -i "*"tar tzf -"*) cat > "$CHECKED"; [ "$BROKEN" != snapshot ] ;;
        "run --rm -i "*"tar xzf -"*) cat > "$EXTRACTED" ;;
        "ps "*) [ "$BROKEN" != ps ] && printf "$RUNNING" ;;
    esac
}
date() { echo 20260428-103045; }
grep() { return 2; }  # a name that cannot be looked up is not a server that is stopped
export -f docker date grep
umask 000
exec bash "$0" "$@" <<< "$ANSWER"
"""


class Run:
    """One run of a shell script in a folder of its own."""

    def __init__(self, tmp_path: Path, script: str, *args: str, broken: str = "", running: str = "", answer: str = "") -> None:
        source = tmp_path / "source"
        source.write_bytes(_SNAPSHOT)
        calls = tmp_path / "calls"
        self.extracted = tmp_path / "extracted"
        self.sent = tmp_path / "sent"
        self.during = tmp_path / "during"
        self.checked = tmp_path / "checked"
        self.result = subprocess.run(
            [_bash_executable(), "-c", _DOCKER, (_SCRIPTS / script).as_posix(), *args],
            cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
            env={
                **os.environ, "BROKEN": broken, "RUNNING": running, "ANSWER": answer,
                "SOURCE": source.as_posix(), "CALLS": calls.as_posix(), "SENT": self.sent.as_posix(),
                "DURING": self.during.as_posix(), "CHECKED": self.checked.as_posix(),
                "EXTRACTED": self.extracted.as_posix(),
                "JOHNNY_FIVE_VOLUME": "j5-volume", "JOHNNY_FIVE_CONTAINER": "j5-server",
            },
        )
        self.calls: list[str] = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        self.work: list[str] = [call for call in self.calls if "|run " in call or "|exec " in call]


def _snapshots(folder: Path) -> list[Path]:
    return sorted(folder.glob("j5-volume-*.tar.gz"))


_SERVER_RUNS = pytest.mark.parametrize("running", ["", r"other\nj5-server\n"], ids=["server-stopped", "server-running"])


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------


@_SERVER_RUNS
def test_backup_saves_exactly_what_the_container_wrote(tmp_path: Path, running: str) -> None:
    run = Run(tmp_path, "backup-volume.sh", "backups", running=running)
    assert run.result.returncode == 0, run.result.stderr
    [snapshot] = _snapshots(tmp_path / "backups")
    assert snapshot.read_bytes() == _SNAPSHOT


def test_backup_lets_a_running_server_copy_its_own_database(tmp_path: Path) -> None:
    """tar can read half of a change that the server makes meanwhile (issue #88)."""
    run = Run(tmp_path, "backup-volume.sh", "backups", running=r"other\nj5-server\n")
    assert run.work == ["1|exec -i j5-server python - /data"]
    assert {call.split()[0] for call in run.calls} == {"1|volume", "1|ps", "1|exec"}  # it is not paused or stopped
    assert run.sent.read_bytes() == (_SCRIPTS / "volume-snapshot.py").read_bytes()
    assert any("--filter volume=j5-volume " in call for call in run.calls)  # not the server of another volume


@pytest.mark.parametrize("running", ["", r"j5-server-2\n"], ids=["none", "another"])
def test_backup_works_without_a_running_server(tmp_path: Path, running: str) -> None:
    run = Run(tmp_path, "backup-volume.sh", "backups", running=running)
    [call] = run.work
    assert "|run " in call and "j5-volume:/data:ro" in call


@_SERVER_RUNS
@pytest.mark.skipif(os.name == "nt", reason="Windows has no mode bits")
def test_only_the_user_can_read_a_backup(tmp_path: Path, running: str) -> None:
    """It holds every memory's text. A container would have made it root's, readable by all."""
    assert Run(tmp_path, "backup-volume.sh", "backups", running=running).result.returncode == 0
    folder = tmp_path / "backups"
    [snapshot] = _snapshots(folder)
    assert oct(stat.S_IMODE(snapshot.stat().st_mode)) == "0o600"
    assert snapshot.stat().st_uid == os.getuid()
    assert oct(stat.S_IMODE(folder.stat().st_mode)) == "0o700"
    during = Run(tmp_path, "backup-volume.sh", "backups", running=running).during.read_text(encoding="utf-8")
    [unfinished] = [line for line in during.splitlines() if "partial" in line]
    assert unfinished.startswith("-rw------- ")


@pytest.mark.skipif(os.name == "nt", reason="Windows has no mode bits")
def test_a_folder_that_exists_keeps_its_mode(tmp_path: Path) -> None:
    folder = tmp_path / "backups"
    folder.mkdir()
    folder.chmod(0o755)
    assert Run(tmp_path, "backup-volume.sh", "backups").result.returncode == 0
    assert oct(stat.S_IMODE(folder.stat().st_mode)) == "0o755"


@_SERVER_RUNS
def test_a_backup_never_replaces_an_earlier_one(tmp_path: Path, running: str) -> None:
    """Two that start in the same second have the same name."""
    folder = tmp_path / "backups"
    folder.mkdir()
    earlier = folder / "j5-volume-20260428-103045.tar.gz"
    earlier.write_bytes(b"earlier")
    run = Run(tmp_path, "backup-volume.sh", "backups", running=running)
    assert run.result.returncode != 0
    assert "ERROR" in run.result.stderr
    assert [p.name for p in folder.iterdir()] == [earlier.name]
    assert earlier.read_bytes() == b"earlier"


@_SERVER_RUNS
def test_a_failed_backup_leaves_no_file_behind(tmp_path: Path, running: str) -> None:
    run = Run(tmp_path, "backup-volume.sh", "backups", broken="backup", running=running)
    assert run.result.returncode != 0
    assert list((tmp_path / "backups").iterdir()) == []


@_SERVER_RUNS
def test_an_unfinished_backup_does_not_look_like_a_snapshot(tmp_path: Path, running: str) -> None:
    """A backup that is killed cannot clean up, so its file has another name until it is complete."""
    run = Run(tmp_path, "backup-volume.sh", "backups", running=running)
    assert "j5-volume-" not in run.during.read_text(encoding="utf-8")
    assert [p.name for p in (tmp_path / "backups").iterdir()] == [p.name for p in _snapshots(tmp_path / "backups")]


def test_backup_stops_when_it_cannot_tell_whether_the_server_runs(tmp_path: Path) -> None:
    """Taking that for a stopped server would run tar beside one that writes."""
    run = Run(tmp_path, "backup-volume.sh", "backups", broken="ps")
    assert run.result.returncode != 0
    assert run.work == []
    assert _snapshots(tmp_path / "backups") == []


# ---------------------------------------------------------------------------
# The copy that the server's container makes
# ---------------------------------------------------------------------------


@pytest.fixture()
def data(tmp_path: Path) -> Path:
    """A data folder like the volume's: a database in WAL mode, and other files."""
    folder = tmp_path / "data"
    (folder / "_graph_cache").mkdir(parents=True)
    (folder / "_graph_cache" / "graph.json").write_text("{}", encoding="utf-8")
    (folder / "memory.db.before-access-reset-20261227-120000").write_bytes(b"an older copy")
    with closing(sqlite3.connect(folder / "memory.db")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, content TEXT, access_count INTEGER)")
        conn.execute("CREATE INDEX by_count ON memories (access_count)")
        conn.executemany("INSERT INTO memories (content, access_count) VALUES (?, 0)", (("x" * 3000,) for _ in range(3000)))
        conn.commit()
    return folder


def _snapshot(data: Path, target: Path) -> Path:
    """Run the script as the container does, from standard input, and unpack the result."""
    made = subprocess.run(
        [sys.executable, "-", str(data)], input=(_SCRIPTS / "volume-snapshot.py").read_bytes(),
        env={**os.environ, "MEMORY_DB_PATH": str(data / "memory.db")}, capture_output=True, timeout=60, check=False,
    )
    assert made.returncode == 0, made.stderr.decode()
    archive = target.with_suffix(".tar.gz")
    archive.write_bytes(made.stdout)
    with tarfile.open(archive) as tar:
        tar.extractall(target, filter="data")
    return target


def test_a_snapshot_is_intact_while_the_server_writes(data: Path, tmp_path: Path) -> None:
    stop = threading.Event()

    def write() -> None:
        n = 0
        while not stop.is_set():
            n += 1
            # A connection per write, as the server does: closing it moves the
            # change from the -wal file into the database file.
            with closing(sqlite3.connect(data / "memory.db", timeout=30)) as conn:
                conn.executemany(
                    "UPDATE memories SET access_count = access_count + ?, content = ? WHERE id = ?",
                    [(n, str(n) * 900, 1 + (n * 37 + i * 61) % 3000) for i in range(60)],
                )
                conn.execute("INSERT INTO memories (content, access_count) VALUES (?, 1)", ("y" * 3000,))
                conn.commit()

    writer = threading.Thread(target=write)
    writer.start()
    try:
        folders = [_snapshot(data, tmp_path / f"snapshot-{n}") for n in range(4)]
    finally:
        stop.set()
        writer.join()

    for folder in folders:
        with closing(sqlite3.connect(folder / "memory.db")) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            rows: int = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    assert rows > 3000  # the writer did write


def test_a_snapshot_has_the_latest_change_and_every_other_file(data: Path, tmp_path: Path) -> None:
    with closing(sqlite3.connect(data / "memory.db")) as conn:
        conn.execute("UPDATE memories SET content = 'latest' WHERE id = 1")
        conn.commit()
        assert (data / "memory.db-wal").stat().st_size  # so far only in there
        folder = _snapshot(data, tmp_path / "snapshot")

    with closing(sqlite3.connect(folder / "memory.db")) as conn:
        assert conn.execute("SELECT content FROM memories WHERE id = 1").fetchone() == ("latest",)
    # The -wal and -shm files belong to the live database, not to the copy.
    files = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()} - {"memory.db-wal", "memory.db-shm"}
    others = {"memory.db.before-access-reset-20261227-120000", "_graph_cache/graph.json"}
    assert files == {"memory.db"} | others
    assert all((folder / name).read_bytes() == (data / name).read_bytes() for name in others)
    with tarfile.open(tmp_path / "snapshot.tar.gz") as tar:
        assert not [name for name in tar.getnames() if name.endswith(("-wal", "-shm"))]


def test_a_snapshot_never_looks_at_the_files_that_the_server_can_remove(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SQLite deletes -wal and -shm when the last connection closes, also between a listing and a look."""
    look = tarfile.TarFile.gettarinfo

    def gone(self: tarfile.TarFile, name=None, arcname=None, fileobj=None) -> tarfile.TarInfo:  # noqa: ANN001
        if str(name).endswith(("-wal", "-shm")):
            raise FileNotFoundError(name)
        return look(self, name, arcname, fileobj)

    monkeypatch.setattr(tarfile.TarFile, "gettarinfo", gone)
    monkeypatch.setenv("MEMORY_DB_PATH", str(data / "memory.db"))
    monkeypatch.setattr(sys, "argv", ["-", str(data)])
    output = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=output))
    with closing(sqlite3.connect(data / "memory.db")) as conn:
        conn.execute("UPDATE memories SET content = 'latest' WHERE id = 1")
        conn.commit()
        assert (data / "memory.db-wal").exists()
        runpy.run_path(str(_SCRIPTS / "volume-snapshot.py"), run_name="__main__")

    output.seek(0)
    with tarfile.open(fileobj=output) as tar:
        assert "./memory.db" in tar.getnames()


@pytest.mark.skipif(os.name == "nt", reason="Windows has no mode bits")
def test_a_snapshot_keeps_the_mode_of_the_database(data: Path, tmp_path: Path) -> None:
    (data / "memory.db").chmod(0o600)
    folder = _snapshot(data, tmp_path / "snapshot")
    assert oct(stat.S_IMODE((folder / "memory.db").stat().st_mode)) == "0o600"


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


@pytest.fixture()
def saved(tmp_path: Path) -> str:
    (tmp_path / "saved.tar.gz").write_bytes(_SNAPSHOT)
    return "saved.tar.gz"


def test_restore_unpacks_the_snapshot_after_the_wipe(tmp_path: Path, saved: str) -> None:
    run = Run(tmp_path, "restore-volume.sh", "-y", saved, running=r"j5-server\n")
    assert run.result.returncode == 0, run.result.stderr
    assert run.checked.read_bytes() == run.extracted.read_bytes() == _SNAPSHOT
    names = ("tzf", "stop j5-server", "rm -rf", "xzf", "start j5-server")
    steps = [name for call in run.calls for name in names if name in call]
    assert steps == list(names)


def test_restore_asks_first(tmp_path: Path, saved: str) -> None:
    """The snapshot is read after the answer, which can take any time, so that it is still the one that is there."""
    run = Run(tmp_path, "restore-volume.sh", saved, answer="no", running=r"j5-server\n")
    assert run.result.returncode == 0
    assert run.work == [] and not any("|stop " in call for call in run.calls)

    run = Run(tmp_path, "restore-volume.sh", saved, answer="yes", running=r"j5-server\n")
    assert run.result.returncode == 0, run.result.stderr
    assert run.extracted.read_bytes() == _SNAPSHOT


def test_restore_changes_nothing_when_the_snapshot_cannot_be_read(tmp_path: Path, saved: str) -> None:
    run = Run(tmp_path, "restore-volume.sh", "-y", saved, broken="snapshot", running=r"j5-server\n")
    assert run.result.returncode != 0
    assert not any("rm -rf" in call or "|stop " in call for call in run.calls)


def test_restore_wipes_nothing_when_it_cannot_tell_whether_the_server_runs(tmp_path: Path, saved: str) -> None:
    run = Run(tmp_path, "restore-volume.sh", "-y", saved, broken="ps")
    assert run.result.returncode != 0
    assert not any("rm -rf" in call for call in run.calls)


# ---------------------------------------------------------------------------
# Git Bash on Windows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "args"), [("backup-volume.sh", ["backups"]), ("restore-volume.sh", ["-y", "saved.tar.gz"])],
)
def test_container_paths_reach_docker_unchanged(tmp_path: Path, saved: str, script: str, args: list[str]) -> None:
    """Git Bash turns an argument like /data into a Windows path unless it is told not to."""
    run = Run(tmp_path, script, *args)
    assert run.work
    assert all(call.startswith("1|") for call in run.work)
    # With the rewriting off, a folder of this computer cannot be mounted by its
    # Git Bash path either, so the snapshot has to go through a pipe.
    assert not any("/backup" in call for call in run.work)
