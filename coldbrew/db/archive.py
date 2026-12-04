"""Pack the database into one compressed file, and unpack it again.

Scheduled runs (Phase 8) start on a fresh computer each time, so the database
travels between runs as coldbrew.db.gz on a separate `data` branch. Text
compresses well: ~21MB of SQLite becomes ~5MB.
"""

import gzip
import shutil
import sqlite3
from pathlib import Path


def pack(db_path: Path, archive_path: Path) -> None:
    # Copy through SQLite's own backup, not the raw file: it's consistent even
    # if something is still writing to the database.
    tmp = archive_path.with_suffix(".tmp.db")
    with sqlite3.connect(db_path) as src, sqlite3.connect(tmp) as dst:
        src.backup(dst)
    with open(tmp, "rb") as f_in, gzip.open(archive_path, "wb", compresslevel=9) as f_out:
        shutil.copyfileobj(f_in, f_out)
    tmp.unlink()


def unpack(archive_path: Path, db_path: Path) -> None:
    with gzip.open(archive_path, "rb") as f_in, open(db_path, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)
    # Fail now, loudly, if the result isn't a healthy database, rather than
    # running (and then saving) on top of a broken one.
    with sqlite3.connect(db_path) as conn:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise ValueError(f"unpacked database failed its integrity check: {result}")
