"""Read and write Coldbrew's SQLite database.

SQLite keeps the whole database in one file (coldbrew.db) with no server to run.
We use Python's built-in sqlite3 module and plain SQL so you can see exactly
what's happening.
"""

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from coldbrew.models import Job, Signal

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
        # Phase 5
        "posted_approx": "INTEGER NOT NULL DEFAULT 0", "company_id": "INTEGER",
        # Phase 6
        "digested_at": "TEXT",
        # Phase 7
        "status": "TEXT", "status_changed_at": "TEXT", "applied_at": "TEXT", "notes": "TEXT",
        "sheet_status": "TEXT", "sheet_notes": "TEXT",
        # Phase 8
        "pruned_at": "TEXT",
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
        # Phase 8
        "duration_s": "REAL NOT NULL DEFAULT 0",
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
    _seed_companies_from_jobs(conn)


def _seed_companies_from_jobs(conn: sqlite3.Connection) -> None:
    """One-time Phase 5 data migration. Before Phase 5, jobs.company held the
    Greenhouse slug ("anthropic") and there was no companies table. This adds
    each of those boards to companies and switches its jobs to the display name
    ("Anthropic"), so the same role from YC and Ashby can match up later."""
    if conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]:
        return  # already done
    slugs = [r[0] for r in conn.execute("SELECT DISTINCT company FROM jobs WHERE source = 'greenhouse'")]
    if not slugs:
        return
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        for slug in slugs:
            name = slug.replace("-", " ").title()
            cur = conn.execute(
                "INSERT INTO companies (name, ats, slug, discovered_via, added_at) VALUES (?, 'greenhouse', ?, 'migrated', ?)",
                (name, slug, now),
            )
            for row in conn.execute("SELECT id, title, location FROM jobs WHERE company = ?", (slug,)).fetchall():
                key = "|".join(p.lower() for p in (name, row["title"], row["location"]))
                conn.execute("UPDATE jobs SET company = ?, company_id = ?, dedupe_key = ? WHERE id = ?",
                             (name, cur.lastrowid, key, row["id"]))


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
                    (source, source_job_id, company, company_id, title, location, url, dedupe_key,
                     posted_at, posted_approx, description, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.source, job.source_job_id, job.company, job.company_id, job.title,
                    job.location, job.url, key,
                    job.posted_at.isoformat() if job.posted_at else None,
                    int(job.posted_approx), job.description, now, now,
                ),
            )
            # rowcount is 1 if a row was inserted, 0 if it was ignored.
            if cursor.rowcount == 1:
                job.id = cursor.lastrowid  # the row id SQLite just assigned
                new_jobs.append(job)
            else:
                duplicates += 1
                # COALESCE keeps the existing description if there is one, and
                # fills it in if it's missing (jobs saved before Phase 3 have none).
                # A newly added description means the job needs filtering again.
                # Pruned jobs (pruned_at set) stay as they are: we emptied their
                # description on purpose, so we don't take it back.
                conn.execute(
                    """
                    UPDATE jobs SET
                        last_seen_at = ?,
                        filter_status = CASE WHEN description IS NULL AND ? IS NOT NULL AND pruned_at IS NULL
                                             THEN NULL ELSE filter_status END,
                        description = CASE WHEN pruned_at IS NULL THEN COALESCE(description, ?) END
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
    input_tokens: int = 0, output_tokens: int = 0, cost_usd: float = 0.0, duration_s: float = 0.0,
) -> None:
    with conn:
        conn.execute(
            """
            INSERT INTO runs (started_at, source, target, fetched, new, duplicates, invalid,
                              passed, review, rejected, input_tokens, output_tokens, cost_usd, duration_s)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (datetime.now(timezone.utc).isoformat(), source, target, fetched, new, duplicates,
             invalid, passed, review, rejected, input_tokens, output_tokens, cost_usd, duration_s),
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
    # Job ignores extra columns (dedupe_key, last_seen_at...) it doesn't define.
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


# ---------------------------------------------------------------------------
# Companies (Phase 5)
# ---------------------------------------------------------------------------

def add_company(
    conn: sqlite3.Connection, name: str, ats: str, slug: str, discovered_via: str,
    website: str | None = None, match_confidence: str = "confirmed",
) -> bool:
    """Start tracking a company. Returns False if this board is already tracked."""
    with conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO companies (name, ats, slug, website, discovered_via, match_confidence, added_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (name, ats, slug.lower(), website, discovered_via, match_confidence,
             datetime.now(timezone.utc).isoformat()),
        )
    return cur.rowcount == 1


def list_companies(conn: sqlite3.Connection, active_only: bool = False, ats: str | None = None) -> list[sqlite3.Row]:
    sql, params = "SELECT * FROM companies WHERE 1=1", []
    if active_only:
        sql += " AND active = 1"
    if ats:
        sql += " AND ats = ?"
        params.append(ats)
    return conn.execute(sql + " ORDER BY ats, name", params).fetchall()


def companies_due(conn: sqlite3.Connection, hours_between_checks: dict[str, float],
                  force: bool = False) -> list[sqlite3.Row]:
    """Active companies whose source is due for another check. YC pages are
    checked less often than job-board APIs (see config.yaml fetch settings)."""
    now = datetime.now(timezone.utc)
    due = []
    for company in list_companies(conn, active_only=True):
        last = company["last_checked_at"]
        hours = hours_between_checks.get(company["ats"], 1)
        if force or not last or (now - datetime.fromisoformat(last)).total_seconds() >= hours * 3600 - 60:
            due.append(company)
    # Order matters when a run has a time limit and can't finish the list:
    # job-board APIs first (fast, one request each), slow YC pages last, and
    # within each group whoever has waited longest (never-checked first).
    due.sort(key=lambda c: (c["ats"] == "yc", c["last_checked_at"] or ""))
    return due


def mark_company_checked(conn: sqlite3.Connection, company_id: int, job_count: int) -> None:
    with conn:
        conn.execute(
            """UPDATE companies SET last_checked_at = ?, last_job_count = ?,
                   consecutive_failures = 0, last_error = NULL WHERE id = ?""",
            (datetime.now(timezone.utc).isoformat(), job_count, company_id),
        )


def mark_company_failed(conn: sqlite3.Connection, company_id: int, error: str,
                        not_found: bool, max_failures: int) -> bool:
    """Record a failed check. A board that's been missing (404) several checks in
    a row is switched off, so we stop asking for it. Network errors and timeouts
    are usually temporary, so they're noted in last_error but don't count toward
    that streak. Returns True if the company was switched off."""
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        if not not_found:
            conn.execute("UPDATE companies SET last_checked_at = ?, last_error = ? WHERE id = ?",
                         (now, error[:300], company_id))
            return False
        conn.execute(
            """UPDATE companies SET last_checked_at = ?, last_error = ?,
                   consecutive_failures = consecutive_failures + 1 WHERE id = ?""",
            (now, error[:300], company_id),
        )
        cur = conn.execute(
            "UPDATE companies SET active = 0 WHERE id = ? AND consecutive_failures >= ?",
            (company_id, max_failures),
        )
        return cur.rowcount == 1


def set_company_active(conn: sqlite3.Connection, ats: str, slug: str, active: bool) -> bool:
    with conn:
        cur = conn.execute("UPDATE companies SET active = ?, consecutive_failures = 0 WHERE ats = ? AND slug = ?",
                           (int(active), ats, slug.lower()))
    return cur.rowcount == 1


def known_websites(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT website FROM companies WHERE website IS NOT NULL")}


def known_urls(conn: sqlite3.Connection, company_id: int) -> frozenset[str]:
    """Job URLs already stored for a company, so sources can skip re-fetching
    details they already have (YC opens one page per job)."""
    rows = conn.execute("SELECT url FROM jobs WHERE company_id = ?", (company_id,))
    return frozenset(r[0] for r in rows)


# --- Digest (Phase 6) -------------------------------------------------------


def jobs_for_digest(conn: sqlite3.Connection, max_age_days: int) -> list[Job]:
    """Jobs Claude kept that haven't been emailed yet, newest first.

    For fuzzy YC dates we go by when Coldbrew first found the job instead,
    so a "~1 month" estimate can't hide a posting we only just discovered."""
    since = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    rows = conn.execute(
        """SELECT * FROM jobs
           WHERE ai_keep = 1 AND filter_status != 'reject' AND digested_at IS NULL
             AND (CASE WHEN posted_approx = 1 OR posted_at IS NULL THEN first_seen_at ELSE posted_at END) >= ?
           ORDER BY posted_at DESC NULLS LAST""",
        (since,),
    )
    return [Job.model_validate(dict(row)) for row in rows]


def mark_digested(conn: sqlite3.Connection, job_ids: list[int]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        conn.executemany("UPDATE jobs SET digested_at = ? WHERE id = ?", [(now, i) for i in job_ids])


def last_runs_since(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    """Runs since a point in time, for the digest's "what happened" footer."""
    return conn.execute("SELECT * FROM runs WHERE started_at >= ? ORDER BY started_at", (since,)).fetchall()


# --- Application tracking (Phase 7) ----------------------------------------

# Your pipeline, in order. "new" is stored as NULL: every job starts there.
STATUSES = ("new", "saved", "applied", "interviewing", "offer", "rejected", "not interested")


def get_job(conn: sqlite3.Connection, job_id: int) -> Job | None:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return Job.model_validate(dict(row)) if row else None


def set_status(conn: sqlite3.Connection, job_id: int, status: str, notes: str | None = None,
               today: str | None = None) -> None:
    """Change a job's status (and optionally its notes). The first time a job
    becomes "applied", today's date is recorded as applied_at."""
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}; use one of: {', '.join(STATUSES)}")
    now = datetime.now(timezone.utc)
    today = today or now.date().isoformat()
    with conn:
        # Inside an UPDATE, column names on the right of "=" mean the row's OLD
        # values, so we can compare old and new status in the same statement.
        conn.execute(
            """UPDATE jobs SET
                   status_changed_at = CASE WHEN COALESCE(status, 'new') != ? THEN ? ELSE status_changed_at END,
                   status = ?,
                   applied_at = CASE WHEN ? = 'applied' AND applied_at IS NULL THEN ? ELSE applied_at END,
                   notes = COALESCE(?, notes)
               WHERE id = ?""",
            (status, now.isoformat(), None if status == "new" else status, status, today, notes, job_id),
        )


def jobs_for_tracker(conn: sqlite3.Connection) -> list[Job]:
    """Jobs that belong in your tracker: everything emailed to you, plus anything
    you've given a status by hand. Newest first."""
    rows = conn.execute(
        """SELECT * FROM jobs WHERE digested_at IS NOT NULL OR status IS NOT NULL
           ORDER BY COALESCE(digested_at, status_changed_at) DESC, id DESC"""
    )
    return [Job.model_validate(dict(row)) for row in rows]


def mark_synced(conn: sqlite3.Connection, synced: list[tuple[int, str, str]]) -> None:
    """Remember what the sheet now says for each job: (job_id, status, notes)."""
    with conn:
        conn.executemany("UPDATE jobs SET sheet_status = ?, sheet_notes = ? WHERE id = ?",
                         [(status, notes, job_id) for job_id, status, notes in synced])


# --- Housekeeping (Phase 8) -------------------------------------------------


def prune(conn: sqlite3.Connection, days: int) -> int:
    """Empty the descriptions of jobs you'll never see: rejected by the rules or
    dropped by Claude, and found more than `days` ago. Their title, link and
    dedupe key stay, so they're still recognised (and skipped) if seen again.
    Descriptions are most of the database's size. Returns how many were pruned."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with conn:
        cur = conn.execute(
            """UPDATE jobs SET description = NULL, pruned_at = ?
               WHERE description IS NOT NULL AND first_seen_at < ?
                 AND (filter_status = 'reject' OR ai_keep = 0)
                 AND digested_at IS NULL AND status IS NULL   -- never anything you've seen or tracked""",
            (datetime.now(timezone.utc).isoformat(), cutoff),
        )
    # Emptied space isn't given back to the disk until VACUUM rebuilds the file.
    # (VACUUM can't run inside a transaction, hence outside the `with` block.)
    conn.execute("VACUUM")
    return cur.rowcount


# ---------------------------------------------------------------------------
# Hiring signals (Phase 9)
# ---------------------------------------------------------------------------

def known_signal_urls(conn: sqlite3.Connection) -> set[str]:
    """Every signal link already stored, so we never ask Claude about one twice."""
    return {row[0] for row in conn.execute("SELECT url FROM signals")}


def save_signal(conn: sqlite3.Connection, signal: Signal, model: str) -> int | None:
    """Store one judged signal. Returns its id, or None if the link was already there."""
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO signals
               (kind, source, url, headline, text, posted_by, published_at, first_seen_at,
                keep, company, stage, amount, founder, role, summary, reason, ai_model)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (signal.kind, signal.source, signal.url, signal.headline, signal.text, signal.posted_by,
             signal.published_at.isoformat() if signal.published_at else None, now,
             None if signal.keep is None else int(signal.keep), signal.company, signal.stage,
             signal.amount, signal.founder, signal.role, signal.summary, signal.reason, model),
        )
    return cur.lastrowid if cur.rowcount else None


def signals_for_digest(conn: sqlite3.Connection, max_age_days: int) -> list[Signal]:
    """Kept signals not emailed yet, newest first. Signals go stale fast (a
    round from last month is old news), so the age limit is short."""
    since = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    rows = conn.execute(
        """SELECT * FROM signals
           WHERE keep = 1 AND digested_at IS NULL AND COALESCE(published_at, first_seen_at) >= ?
           ORDER BY COALESCE(published_at, first_seen_at) DESC""",
        (since,),
    )
    return [Signal.model_validate(dict(row)) for row in rows]


def mark_signals_digested(conn: sqlite3.Connection, signal_ids: list[int]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        conn.executemany("UPDATE signals SET digested_at = ? WHERE id = ?", [(now, i) for i in signal_ids])


def list_signals(conn: sqlite3.Connection, kept_only: bool = True, limit: int = 20) -> list[Signal]:
    where = "WHERE keep = 1" if kept_only else ""
    rows = conn.execute(
        f"SELECT * FROM signals {where} ORDER BY COALESCE(published_at, first_seen_at) DESC LIMIT ?", (limit,))
    return [Signal.model_validate(dict(row)) for row in rows]


# --- Phase 10: outreach drafts -------------------------------------------------

def get_signal(conn: sqlite3.Connection, signal_id: int) -> Signal | None:
    row = conn.execute("SELECT * FROM signals WHERE id = ?", (signal_id,)).fetchone()
    return Signal.model_validate(dict(row)) if row else None


def save_draft(conn: sqlite3.Connection, lead_kind: str, lead_id: int, company: str | None,
               to_email: str | None, subject: str, body: str, brief_json: str, status: str,
               gmail_draft_id: str | None, cost_usd: float) -> int:
    with conn:
        cur = conn.execute(
            """
            INSERT INTO drafts (lead_kind, lead_id, company, to_email, subject, body, brief_json,
                                status, gmail_draft_id, cost_usd, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (lead_kind, lead_id, company, to_email, subject, body, brief_json, status,
             gmail_draft_id, cost_usd, datetime.now(timezone.utc).isoformat()),
        )
    return cur.lastrowid


def drafts_for_lead(conn: sqlite3.Connection, lead_kind: str, lead_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM drafts WHERE lead_kind = ? AND lead_id = ? ORDER BY id",
                        (lead_kind, lead_id)).fetchall()


def list_drafts(conn: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM drafts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
