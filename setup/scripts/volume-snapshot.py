"""Write a tar.gz of the data folder to standard output while the server runs.

backup-volume.sh sends this file to the Python in the server's container:

    docker exec -i johnny-five python - /data < volume-snapshot.py > snapshot.tar.gz

tar alone reads the database for several seconds. A write in between can leave
pages from different moments in the archive, and so a damaged database (#88).
SQLite's own backup copies one moment, and the server keeps answering.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path


def main() -> None:
    folder: Path = Path(sys.argv[1]).resolve()
    db: Path = Path(os.environ.get("MEMORY_DB_PATH") or folder / "memory.db").resolve()
    name: str = f"./{db.relative_to(folder).as_posix()}"
    live: set[str] = {name, f"{name}-wal", f"{name}-shm"}
    with tempfile.TemporaryDirectory() as temp:
        copy: Path = Path(temp) / "memory.db"
        with (
            closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=30)) as source,
            closing(sqlite3.connect(copy)) as target,
        ):
            source.backup(target)
        shutil.copymode(db, copy)
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as tar:
            tar.add(folder, ".", filter=lambda member: None if member.name in live else member)
            tar.add(copy, name)


if __name__ == "__main__":
    main()
