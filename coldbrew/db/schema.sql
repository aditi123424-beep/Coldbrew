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
    posted_approx  INTEGER NOT NULL DEFAULT 0, -- 1 if the source only gives fuzzy dates (YC)
    company_id     INTEGER,                  -- which row in companies it came from
    description    TEXT,
    first_seen_at  TEXT NOT NULL,            -- when Coldbrew first found it
    last_seen_at   TEXT NOT NULL,            -- last run that still saw it (spots closed jobs later)
    filter_status  TEXT,                     -- pass / review / reject (NULL = not filtered yet)
    filter_reasons TEXT,                     -- JSON list of reasons, e.g. ["location: London, UK"]
    -- Claude classifier (Phase 4). All NULL until classified.
    ai_keep        INTEGER,                  -- 1 = keep, 0 = drop (SQLite has no true boolean)
    ai_reason      TEXT,                     -- one-line why-it-fits, shown in the digest
    ai_experience  TEXT,
    ai_category    TEXT,
    ai_timing      TEXT,                     -- ASAP / Spring part-time / Summer intern / Full-time
    ai_fit         TEXT,                     -- high / medium
    ai_track       TEXT,                     -- resume track, derived from category via config.yaml
    ai_model       TEXT,
    ai_error       TEXT,                     -- set if classification failed; retried next run
    classified_at  TEXT,
    digested_at    TEXT,                     -- when it went out in a digest email (Phase 6)
    -- Your application tracking (Phase 7)
    status         TEXT,                     -- NULL = new; saved / applied / interviewing / ...
    status_changed_at TEXT,
    applied_at     TEXT,                     -- date you applied (YYYY-MM-DD)
    notes          TEXT,
    -- What Coldbrew last wrote to / read from the Google Sheet. Comparing the
    -- sheet and the database against these tells us which side you changed.
    sheet_status   TEXT,                     -- NULL = not in the sheet yet
    sheet_notes    TEXT,
    pruned_at      TEXT                      -- description emptied by housekeeping (Phase 8)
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
    rejected    INTEGER NOT NULL DEFAULT 0,
    -- Claude usage for the run. For a "classify" run: fetched = jobs sent,
    -- passed = kept, rejected = dropped, invalid = errors.
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    duration_s  REAL NOT NULL DEFAULT 0,      -- how long a scheduled `run` took (Phase 8)
    cost_usd      REAL NOT NULL DEFAULT 0
);

-- Companies we watch (Phase 5). Job board APIs only work if you know a
-- company's slug on that board, so this table is Coldbrew's list of
-- "where to look". It grows as discovery finds more companies.
CREATE TABLE IF NOT EXISTS companies (
    id                    INTEGER PRIMARY KEY,
    name                  TEXT NOT NULL,      -- display name, also used in jobs.company
    ats                   TEXT NOT NULL,      -- greenhouse / lever / ashby / workable / yc
    slug                  TEXT NOT NULL,      -- the company's id on that board
    website               TEXT,
    discovered_via        TEXT NOT NULL,      -- manual / migrated / yc_probe / web_search
    match_confidence      TEXT NOT NULL DEFAULT 'confirmed', -- confirmed / probable (slug guessed)
    active                INTEGER NOT NULL DEFAULT 1,        -- 0 = stop checking
    added_at              TEXT NOT NULL,
    last_checked_at       TEXT,
    last_job_count        INTEGER,
    consecutive_failures  INTEGER NOT NULL DEFAULT 0,
    last_error            TEXT,
    UNIQUE (ats, slug)                        -- never track the same board twice
);

-- Hiring signals (Phase 9): funding news and "we're hiring" posts. Each one is
-- stored once (by URL), whether Claude kept it or not, so it's never judged
-- (or paid for) twice.
CREATE TABLE IF NOT EXISTS signals (
    id            INTEGER PRIMARY KEY,
    kind          TEXT NOT NULL,             -- funding / hiring_post
    source        TEXT NOT NULL,             -- feed name, or X
    url           TEXT NOT NULL UNIQUE,      -- dedupe: same link = same signal
    headline      TEXT NOT NULL,
    text          TEXT,
    posted_by     TEXT,
    published_at  TEXT,
    first_seen_at TEXT NOT NULL,
    -- Claude's reading. Facts only from the text; NULL when not stated.
    keep          INTEGER,
    company       TEXT,
    stage         TEXT,
    amount        TEXT,
    founder       TEXT,
    role          TEXT,
    summary       TEXT,
    reason        TEXT,
    ai_model      TEXT,
    digested_at   TEXT                       -- when it went out in a digest
);

-- Phase 10: outreach drafts you approved or threw away. Coldbrew never sends
-- them; an approved one is saved to your Gmail Drafts folder.
CREATE TABLE IF NOT EXISTS drafts (
    id              INTEGER PRIMARY KEY,
    lead_kind       TEXT NOT NULL,             -- job / signal
    lead_id         INTEGER NOT NULL,
    company         TEXT,
    to_email        TEXT,                      -- only an address found published on a page
    subject         TEXT NOT NULL,
    body            TEXT NOT NULL,
    brief_json      TEXT NOT NULL,             -- the checked facts the draft was written from
    status          TEXT NOT NULL,             -- approved / discarded
    gmail_draft_id  TEXT,
    cost_usd        REAL NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);
