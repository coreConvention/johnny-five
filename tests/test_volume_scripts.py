"""The volume backup and restore scripts, run with a stand-in for docker.

The stand-in notes every call and does the part of ``tar`` that matters here:
it writes the snapshot to its output, or reads one from its input.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from tests.test_hook_contracts import _bash_executable

_SCRIPTS = Path(__file__).parent.parent / "setup" / "scripts"
_SNAPSHOT: bytes = b"\x1f\x8b snapshot\r\n\x00\xff"

_DOCKER = r"""
docker() {
    printf '%s|%s\n' "${MSYS_NO_PATHCONV:-}" "$*" >> "$CALLS"
    case "$*" in
        *"tar czf -"*) [ "$BROKEN" = backup ] && { printf part; return 1; }; cat "$SOURCE" ;;
        *"tar tzf -"*) cat > /dev/null; [ "$BROKEN" != snapshot ] ;;
        *"tar xzf -"*) cat > "$EXTRACTED" ;;
        *"ps "*) echo j5-test ;;
    esac
}
"""


class Run:
    """One run of a script in a folder of its own."""

    def __init__(self, tmp_path: Path, script: str, *args: str, broken: str = "") -> None:
        source = tmp_path / "source"
        source.write_bytes(_SNAPSHOT)
        calls = tmp_path / "calls"
        self.extracted = tmp_path / "extracted"
        text: str = (_SCRIPTS / script).read_text(encoding="utf-8").replace("\r\n", "\n")
        self.result = subprocess.run(
            [_bash_executable(), "-c", f"umask 000\n{_DOCKER}\n{text}", script, *args],
            cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
            env={
                **os.environ, "BROKEN": broken, "SOURCE": source.as_posix(), "CALLS": calls.as_posix(),
                "EXTRACTED": self.extracted.as_posix(), "JOHNNY_FIVE_VOLUME": "j5-test", "JOHNNY_FIVE_CONTAINER": "j5-test",
            },
        )
        self.calls: list[str] = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        self.runs: list[str] = [call for call in self.calls if "|run " in call]


def _snapshots(folder: Path) -> list[Path]:
    return sorted(folder.glob("j5-volume-*.tar.gz"))


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------


def test_backup_saves_what_tar_wrote(tmp_path: Path) -> None:
    run = Run(tmp_path, "backup-volume.sh", "backups")
    assert run.result.returncode == 0, run.result.stderr
    [snapshot] = _snapshots(tmp_path / "backups")
    assert snapshot.read_bytes() == _SNAPSHOT


@pytest.mark.skipif(os.name == "nt", reason="Windows has no mode bits")
def test_only_the_user_can_read_a_backup(tmp_path: Path) -> None:
    """It holds every memory's text. A container would have made it root's, readable by all."""
    assert Run(tmp_path, "backup-volume.sh", "backups").result.returncode == 0
    folder = tmp_path / "backups"
    [snapshot] = _snapshots(folder)
    assert oct(stat.S_IMODE(snapshot.stat().st_mode)) == "0o600"
    assert snapshot.stat().st_uid == os.getuid()
    assert oct(stat.S_IMODE(folder.stat().st_mode)) == "0o700"


def test_a_failed_backup_leaves_no_file_behind(tmp_path: Path) -> None:
    run = Run(tmp_path, "backup-volume.sh", "backups", broken="backup")
    assert run.result.returncode != 0
    assert _snapshots(tmp_path / "backups") == []


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


@pytest.fixture()
def snapshot(tmp_path: Path) -> str:
    (tmp_path / "saved.tar.gz").write_bytes(_SNAPSHOT)
    return "saved.tar.gz"


def test_restore_unpacks_the_snapshot_after_the_wipe(tmp_path: Path, snapshot: str) -> None:
    run = Run(tmp_path, "restore-volume.sh", "-y", snapshot)
    assert run.result.returncode == 0, run.result.stderr
    assert run.extracted.read_bytes() == _SNAPSHOT
    steps = [next(s for s in ("tzf", "rm -rf", "xzf") if s in call) for call in run.runs]
    assert steps == ["tzf", "rm -rf", "xzf"]


def test_restore_wipes_nothing_when_the_snapshot_cannot_be_read(tmp_path: Path, snapshot: str) -> None:
    run = Run(tmp_path, "restore-volume.sh", "-y", snapshot, broken="snapshot")
    assert run.result.returncode != 0
    assert not any("rm -rf" in call or "|stop " in call for call in run.calls)


# ---------------------------------------------------------------------------
# Git Bash on Windows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "args"), [("backup-volume.sh", ["backups"]), ("restore-volume.sh", ["-y", "saved.tar.gz"])],
)
def test_container_paths_reach_docker_unchanged(tmp_path: Path, snapshot: str, script: str, args: list[str]) -> None:
    """Git Bash turns an argument like /data into a Windows path unless it is told not to."""
    run = Run(tmp_path, script, *args)
    assert run.runs
    assert all(call.startswith("1|") for call in run.runs)
    # With the rewriting off, a folder of this computer cannot be mounted by its
    # Git Bash path either, so the snapshot has to go through a pipe.
    assert not any("/backup" in call for call in run.runs)
