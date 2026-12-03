"""Read and write Coldbrew's SQLite database.

SQLite keeps the whole database in one file (coldbrew.db) with no server to run.
We use Python's built-in sqlite3 module and plain SQL so you can see exactly
what's happening.
"""

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from coldbrew.models import Job

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = Path(__file__).with_name("schema.sql")

# Default location is the project folder; COLDBREW_DB lets tests or GitHub Actions
# point somewhere else without changing code.
DEFAULT_DB_PATH = Path(os.environ.get("COLDBREW_DB", PROJECT_ROOT / "coldbrew.db"))


def connect(path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    # Row lets us read columns by name (row["title"]) instead of position (row[4]).
    conn.row_factory = sqlite3.Row
    # Safe to run every time thanks to IF NOT EXISTS.
    conn.executescript(SCHEMA_PATH.read_text())
    return conn


def dedupe_key(job: Job) -> str:
    """Company + title + location, lowercased, so trivial differences don't matter.

    Location is included on purpose: "Account Executive" in NYC and in SF are
    different jobs you'd want to see separately.
    """
    parts = (job.company, job.title, job.location)
    return "|".join(p.lower() for p in parts)


def save_jobs(conn: sqlite3.Connection, jobs: list[Job]) -> tuple[list[Job], int]:
    """Insert jobs we haven't seen; touch last_seen_at on ones we have.

    Returns (new_jobs, duplicate_count).
    """
    now = datetime.now(timezone.utc).isoformat()
    new_jobs: list[Job] = []
    duplicates = 0

    # "with conn" wraps everything in one transaction: either all rows are saved,
    # or (if something crashes halfway) none are. It's also much faster than
    # committing after each row.
    with conn:
        for job in jobs:
            key = dedupe_key(job)
            # INSERT OR IGNORE: if the URL or dedupe_key already exists, the UNIQUE
            # constraint blocks the insert and SQLite silently skips it. The database
            # enforces the dedupe rule, so no code path can accidentally bypass it.
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO jobs
                    (source, source_job_id, company, title, location, url, dedupe_key,
                     posted_at, description, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.source, job.source_job_id, job.company, job.title, job.location,
                    job.url, key,
                    job.posted_at.isoformat() if job.posted_at else None,
                    job.description, now, now,
                ),
            )
            # rowcount is 1 if a row was inserted, 0 if it was ignored.
            if cursor.rowcount == 1:
                new_jobs.append(job)
            else:
                duplicates += 1
                conn.execute(
                    "UPDATE jobs SET last_seen_at = ? WHERE url = ? OR dedupe_key = ?",
                    (now, job.url, key),
                )
    # The "?" placeholders above matter: sqlite3 fills them in safely. Never build
    # SQL by pasting strings together, or a job title like "x'; DROP TABLE jobs"
    # could break or damage the database (SQL injection).
    return new_jobs, duplicates


def log_run(
    conn: sqlite3.Connection, source: str, target: str,
    fetched: int, new: int, duplicates: int, invalid: int,
) -> None:
    with conn:
        conn.execute(
            """
            INSERT INTO runs (started_at, source, target, fetched, new, duplicates, invalid)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (datetime.now(timezone.utc).isoformat(), source, target, fetched, new, duplicates, invalid),
        )


def list_jobs(conn: sqlite3.Connection, limit: int = 25, company: str | None = None) -> list[Job]:
    """Stored jobs, newest posting first. Rows come back as Job objects, so the
    rest of the code never deals with raw database rows."""
    sql = "SELECT * FROM jobs"
    params: list = []
    if company:
        sql += " WHERE company = ?"
        params.append(company)
    sql += " ORDER BY posted_at DESC NULLS LAST LIMIT ?"
    params.append(limit)
    # Job ignores extra columns (id, dedupe_key, first_seen_at...) it doesn't define.
    return [Job.model_validate(dict(row)) for row in conn.execute(sql, params)]


def count_jobs(conn: sqlite3.Connection, company: str | None = None) -> int:
    if company:
        return conn.execute("SELECT COUNT(*) FROM jobs WHERE company = ?", (company,)).fetchone()[0]
    return conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
