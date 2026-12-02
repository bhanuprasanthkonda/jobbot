-- S8 company-first discovery. `company_seeds` is the raw universe (one row per name per seed
-- source; the same company can arrive from H-1B and YC). `companies` becomes the resolved
-- table discovery reads from: ats_type is a known ATS or 'unknown' (probed, nothing found -
-- re-probe after retry_after). last_fetched_at drives the per-run round-robin.
CREATE TABLE company_seeds (
    name        TEXT NOT NULL,
    website     TEXT,
    hint_source TEXT NOT NULL,       -- h1b | yc | levelsfyi | manual | postings
    rank        INTEGER NOT NULL DEFAULT 0,  -- h1b: LCA filings; yc: team size; else 0
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (name, hint_source)
);

ALTER TABLE companies ADD COLUMN resolved_at TEXT;
ALTER TABLE companies ADD COLUMN seed_source TEXT;
ALTER TABLE companies ADD COLUMN retry_after TEXT;
ALTER TABLE companies ADD COLUMN last_fetched_at TEXT;
-- rows written before S8 came from sources.yaml / `sources probe`: already resolved
UPDATE companies SET resolved_at = datetime('now'), seed_source = 'manual' WHERE ats_type IS NOT NULL;
CREATE INDEX idx_companies_ats ON companies(ats_type, blocked, last_fetched_at);
