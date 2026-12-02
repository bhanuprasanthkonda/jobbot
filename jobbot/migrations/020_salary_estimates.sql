-- S7 salary estimates: third-party comp data (levels.fyi, H-1B LCA fallback) for queued
-- postings with no listed salary. Cached by (company_slug, title_key) rather than posting_id
-- - the estimate describes a company+level, not any one posting, so every posting at that
-- company/level shares one row and one lookup (spec: max 1 lookup per (company, level) per
-- month). kind='none' records "we tried, found nothing" so a company/level with no data
-- isn't re-hit inside the 30-day cache window either.
CREATE TABLE salary_estimates (
    company_slug TEXT NOT NULL,
    title_key    TEXT NOT NULL,   -- "<levels.fyi family>:<our seniority bucket>", e.g. "software-engineer:senior_ic"
    low          INTEGER,
    high         INTEGER,
    kind         TEXT NOT NULL CHECK (kind IN ('base', 'total', 'none')),
    source       TEXT NOT NULL,   -- "levels.fyi" | "H-1B LCA"
    url          TEXT,
    fetched_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (company_slug, title_key)
);

-- H-1B LCA disclosure fallback: median base pay by normalised (employer, job title), loaded
-- once by `jobbot salary update-lca` from the DOL's public quarterly xlsx.
CREATE TABLE lca_salaries (
    employer_key  TEXT NOT NULL,
    job_title_key TEXT NOT NULL,
    median_base   INTEGER NOT NULL,
    n             INTEGER NOT NULL DEFAULT 1,
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (employer_key, job_title_key)
);
