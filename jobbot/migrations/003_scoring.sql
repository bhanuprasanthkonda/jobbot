-- S2 scoring: `near_home` flag (Tier-0 "near home base" string match) and a `score_failed`
-- status (local model exhausted its retry, no cloud fallback in local_only). SQLite has no
-- ALTER ... CHECK, so the status enum change means rebuilding the table; requires
-- PRAGMA foreign_keys=OFF around this migration (jobbot/db.py migrate()).
CREATE TABLE postings_new (
    id              INTEGER PRIMARY KEY,
    source          TEXT NOT NULL,
    external_id     TEXT NOT NULL,
    url             TEXT,
    company         TEXT,
    title           TEXT,
    location        TEXT,
    remote          INTEGER,
    salary_min      INTEGER,
    salary_max      INTEGER,
    salary_currency TEXT,
    description     TEXT,
    requirements    TEXT,
    ats_type        TEXT,
    apply_url       TEXT,
    posted_at       TEXT,
    discovered_at   TEXT NOT NULL DEFAULT (datetime('now')),
    dedupe_hash     TEXT,
    status          TEXT NOT NULL DEFAULT 'new'
        CHECK (status IN ('new','rejected_filter','filtered','scored','below_threshold','queued','approved','submitted','skipped','score_failed')),
    reason          TEXT,
    function        TEXT,
    seniority       TEXT,
    near_home       INTEGER NOT NULL DEFAULT 0,
    UNIQUE (source, external_id)
);
INSERT INTO postings_new (id, source, external_id, url, company, title, location, remote,
    salary_min, salary_max, salary_currency, description, requirements, ats_type, apply_url,
    posted_at, discovered_at, dedupe_hash, status, reason, function, seniority)
SELECT id, source, external_id, url, company, title, location, remote,
    salary_min, salary_max, salary_currency, description, requirements, ats_type, apply_url,
    posted_at, discovered_at, dedupe_hash, status, reason, function, seniority
FROM postings;
DROP TABLE postings;
ALTER TABLE postings_new RENAME TO postings;
CREATE INDEX idx_postings_status ON postings(status);
CREATE INDEX idx_postings_dedupe ON postings(dedupe_hash);
