-- S3 digest: first_seen/last_seen + missed_runs so discovery can tell a posting that
-- vanished from its source (closed after 3 runs) from one that's just old; seen/
-- not_interested/starred for the dashboard's per-posting queue actions (independent of the
-- pipeline `status` column, which discovery/scoring own). SQLite has no ALTER ... CHECK, so
-- adding 'closed' to the status enum means the same table-rebuild pattern as migration 003.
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
        CHECK (status IN ('new','rejected_filter','filtered','scored','below_threshold','queued','approved','submitted','skipped','score_failed','closed')),
    reason          TEXT,
    function        TEXT,
    seniority       TEXT,
    near_home       INTEGER NOT NULL DEFAULT 0,
    first_seen      TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen       TEXT NOT NULL DEFAULT (datetime('now')),
    missed_runs     INTEGER NOT NULL DEFAULT 0,
    seen            INTEGER NOT NULL DEFAULT 0,
    not_interested  INTEGER NOT NULL DEFAULT 0,
    starred         INTEGER NOT NULL DEFAULT 0,
    UNIQUE (source, external_id)
);
INSERT INTO postings_new (id, source, external_id, url, company, title, location, remote,
    salary_min, salary_max, salary_currency, description, requirements, ats_type, apply_url,
    posted_at, discovered_at, dedupe_hash, status, reason, function, seniority, near_home,
    first_seen, last_seen)
SELECT id, source, external_id, url, company, title, location, remote,
    salary_min, salary_max, salary_currency, description, requirements, ats_type, apply_url,
    posted_at, discovered_at, dedupe_hash, status, reason, function, seniority, near_home,
    discovered_at, discovered_at
FROM postings;
DROP TABLE postings;
ALTER TABLE postings_new RENAME TO postings;
CREATE INDEX idx_postings_status ON postings(status);
CREATE INDEX idx_postings_dedupe ON postings(dedupe_hash);
