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
    live: set[Path] = {db, db.with_name(f"{db.name}-wal"), db.with_name(f"{db.name}-shm")}

    def name(path: Path) -> str:
        return f"./{path.relative_to(folder).as_posix()}"

    with tempfile.TemporaryDirectory() as temp:
        copy: Path = Path(temp) / "memory.db"
        with (
            closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=30)) as source,
            closing(sqlite3.connect(copy)) as target,
        ):
            source.backup(target)
        shutil.copymode(db, copy)
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as tar:
            tar.add(folder, ".", recursive=False)
            # One by one: tar.add on the folder would look at the live files too,
            # and the server can remove its -wal and -shm files at any moment.
            for path in sorted(set(folder.rglob("*")) - live):
                tar.add(path, name(path), recursive=False)
            tar.add(copy, name(db))


if __name__ == "__main__":
    main()
