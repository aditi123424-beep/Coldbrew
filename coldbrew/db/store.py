"""Read and write Coldbrew's SQLite database.

SQLite keeps the whole database in one file (coldbrew.db) with no server to run.
We use Python's built-in sqlite3 module and plain SQL so you can see exactly
what's happening.
"""

import json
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
    migrate(conn)
    return conn


# Columns added after a table was first created. "CREATE TABLE IF NOT EXISTS"
# skips tables that already exist, so it can't add columns to your existing
# database. This list does. To add a column in a future phase: put it in
# schema.sql (for brand-new databases) AND here (for existing ones).
ADDED_COLUMNS = {
    "jobs": {
        # Phase 3
        "filter_status": "TEXT", "filter_reasons": "TEXT",
        # Phase 4
        "ai_keep": "INTEGER", "ai_reason": "TEXT", "ai_experience": "TEXT",
        "ai_category": "TEXT", "ai_timing": "TEXT", "ai_fit": "TEXT",
        "ai_track": "TEXT", "ai_model": "TEXT", "ai_error": "TEXT", "classified_at": "TEXT",
    },
    "runs": {
        # Phase 3
        "passed": "INTEGER NOT NULL DEFAULT 0",
        "review": "INTEGER NOT NULL DEFAULT 0",
        "rejected": "INTEGER NOT NULL DEFAULT 0",
        # Phase 4
        "input_tokens": "INTEGER NOT NULL DEFAULT 0",
        "output_tokens": "INTEGER NOT NULL DEFAULT 0",
        "cost_usd": "REAL NOT NULL DEFAULT 0",
    },
}


def migrate(conn: sqlite3.Connection) -> None:
    with conn:
        for table, columns in ADDED_COLUMNS.items():
            # PRAGMA table_info lists a table's current columns.
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, col_type in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {col_type}")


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
                # COALESCE keeps the existing description if there is one, and
                # fills it in if it's missing (jobs saved before Phase 3 have none).
                # A newly added description means the job needs filtering again.
                conn.execute(
                    """
                    UPDATE jobs SET
                        last_seen_at = ?,
                        filter_status = CASE WHEN description IS NULL AND ? IS NOT NULL
                                             THEN NULL ELSE filter_status END,
                        description = COALESCE(description, ?)
                    WHERE url = ? OR dedupe_key = ?
                    """,
                    (now, job.description, job.description, job.url, key),
                )
    # The "?" placeholders above matter: sqlite3 fills them in safely. Never build
    # SQL by pasting strings together, or a job title like "x'; DROP TABLE jobs"
    # could break or damage the database (SQL injection).
    return new_jobs, duplicates


def log_run(
    conn: sqlite3.Connection, source: str, target: str,
    fetched: int, new: int, duplicates: int, invalid: int,
    passed: int = 0, review: int = 0, rejected: int = 0,
    input_tokens: int = 0, output_tokens: int = 0, cost_usd: float = 0.0,
) -> None:
    with conn:
        conn.execute(
            """
            INSERT INTO runs (started_at, source, target, fetched, new, duplicates, invalid,
                              passed, review, rejected, input_tokens, output_tokens, cost_usd)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (datetime.now(timezone.utc).isoformat(), source, target, fetched, new, duplicates,
             invalid, passed, review, rejected, input_tokens, output_tokens, cost_usd),
        )


def _where(
    company: str | None, status: str | None, unfiltered: bool = False,
    to_classify: bool = False, kept: bool = False,
) -> tuple[str, list]:
    """Build a WHERE clause from optional filters, keeping values as ? placeholders."""
    clauses, params = [], []
    if to_classify:
        # Survivors of the rules filter that Claude hasn't judged yet
        # (or whose last attempt failed: classified_at stays NULL on error).
        clauses.append("filter_status IN ('pass', 'review') AND classified_at IS NULL")
    if kept:
        # Claude said keep AND the rules haven't since rejected it (e.g. after
        # you tightened config.yaml and re-ran `filter`).
        clauses.append("ai_keep = 1 AND filter_status != 'reject'")
    if company:
        clauses.append("company = ?")
        params.append(company)
    if status:
        clauses.append("filter_status = ?")
        params.append(status)
    if unfiltered:
        clauses.append("filter_status IS NULL")
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def list_jobs(
    conn: sqlite3.Connection, limit: int | None = 25,
    company: str | None = None, status: str | None = None, unfiltered: bool = False,
    to_classify: bool = False, kept: bool = False,
) -> list[Job]:
    """Stored jobs, newest posting first. Rows come back as Job objects, so the
    rest of the code never deals with raw database rows."""
    where, params = _where(company, status, unfiltered, to_classify, kept)
    sql = f"SELECT * FROM jobs{where} ORDER BY posted_at DESC NULLS LAST"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    # Job ignores extra columns (dedupe_key, first_seen_at...) it doesn't define.
    return [Job.model_validate(dict(row)) for row in conn.execute(sql, params)]


def count_jobs(conn: sqlite3.Connection, company: str | None = None, status: str | None = None,
               kept: bool = False) -> int:
    where, params = _where(company, status, kept=kept)
    return conn.execute(f"SELECT COUNT(*) FROM jobs{where}", params).fetchone()[0]


def save_verdicts(conn: sqlite3.Connection, verdicts: list[tuple[int, str, list[str]]]) -> None:
    """verdicts: (job id, status, reasons). Reasons are stored as JSON text."""
    with conn:
        conn.executemany(
            "UPDATE jobs SET filter_status = ?, filter_reasons = ? WHERE id = ?",
            [(status, json.dumps(reasons), job_id) for job_id, status, reasons in verdicts],
        )


def save_classification(conn: sqlite3.Connection, job_id: int, model: str,
                        classification: dict | None, error: str | None) -> None:
    """Store Claude's verdict for one job. On error, classified_at stays NULL so
    the job is retried on the next `classify` run."""
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        if error:
            conn.execute("UPDATE jobs SET ai_error = ?, ai_model = ? WHERE id = ?", (error, model, job_id))
            return
        c = classification
        conn.execute(
            """
            UPDATE jobs SET
                ai_keep = ?, ai_reason = ?, ai_experience = ?, ai_category = ?,
                ai_timing = ?, ai_fit = ?, ai_track = ?, ai_model = ?,
                ai_error = NULL, classified_at = ?
            WHERE id = ?
            """,
            (int(c["keep"]), c["reason"], c["detected_experience"], c["category"],
             c["timing_tag"], c["fit"], c["resume_track"], model, now, job_id),
        )
