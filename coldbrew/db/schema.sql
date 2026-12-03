-- Coldbrew database schema.
-- "IF NOT EXISTS" means running this again never wipes data, so new tables can be
-- added in later phases just by appending them here.
-- Times are stored as ISO 8601 text in UTC (e.g. 2026-12-03T14:00:00+00:00),
-- which sorts correctly as plain text.

CREATE TABLE IF NOT EXISTS jobs (
    id             INTEGER PRIMARY KEY,
    source         TEXT NOT NULL,
    source_job_id  TEXT NOT NULL,
    company        TEXT NOT NULL,
    title          TEXT NOT NULL,
    location       TEXT NOT NULL DEFAULT '',
    url            TEXT NOT NULL UNIQUE,     -- dedupe rule 1: same URL = same job
    dedupe_key     TEXT NOT NULL UNIQUE,     -- dedupe rule 2: same company+title+location
    posted_at      TEXT,                     -- when the company posted it (may be unknown)
    description    TEXT,
    first_seen_at  TEXT NOT NULL,            -- when Coldbrew first found it
    last_seen_at   TEXT NOT NULL,            -- last run that still saw it (spots closed jobs later)
    filter_status  TEXT,                     -- pass / review / reject (NULL = not filtered yet)
    filter_reasons TEXT                      -- JSON list of reasons, e.g. ["location: London, UK"]
);

CREATE INDEX IF NOT EXISTS idx_jobs_posted_at ON jobs (posted_at);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    started_at  TEXT NOT NULL,
    source      TEXT NOT NULL,
    target      TEXT NOT NULL,               -- e.g. the board token fetched
    fetched     INTEGER NOT NULL,
    new         INTEGER NOT NULL,
    duplicates  INTEGER NOT NULL,
    invalid     INTEGER NOT NULL DEFAULT 0,  -- jobs that failed validation and were skipped
    passed      INTEGER NOT NULL DEFAULT 0,  -- filter results for jobs checked this run
    review      INTEGER NOT NULL DEFAULT 0,
    rejected    INTEGER NOT NULL DEFAULT 0
);
