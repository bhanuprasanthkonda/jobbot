-- Initial schema. prompt_version added to scores/tailored (rules: cache by (model, prompt_version)).
CREATE TABLE postings (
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
        CHECK (status IN ('new','rejected_filter','filtered','scored','below_threshold','queued','approved','submitted','skipped')),
    UNIQUE (source, external_id)
);
CREATE INDEX idx_postings_status ON postings(status);
CREATE INDEX idx_postings_dedupe ON postings(dedupe_hash);

CREATE TABLE scores (
    posting_id     INTEGER NOT NULL REFERENCES postings(id),
    model          TEXT NOT NULL,
    prompt_version INTEGER NOT NULL,
    fit            INTEGER NOT NULL,
    function       TEXT,
    seniority      TEXT,
    reasons        TEXT,   -- json
    red_flags      TEXT,   -- json
    scored_at      TEXT NOT NULL DEFAULT (datetime('now')),
    tokens_in      INTEGER,
    tokens_out     INTEGER,
    PRIMARY KEY (posting_id, model, prompt_version)
);

CREATE TABLE tailored (
    posting_id      INTEGER NOT NULL REFERENCES postings(id),
    model           TEXT NOT NULL,
    prompt_version  INTEGER NOT NULL,
    resume_md       TEXT,
    resume_pdf_path TEXT,
    answers         TEXT,   -- json
    tokens_in       INTEGER,
    tokens_out      INTEGER,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (posting_id, model, prompt_version)
);

CREATE TABLE applications (
    posting_id   INTEGER PRIMARY KEY REFERENCES postings(id),
    status       TEXT NOT NULL
        CHECK (status IN ('approved','submitting','submitted','failed','needs_human')),
    submitted_at TEXT,
    receipt_dir  TEXT,
    error        TEXT
);

CREATE TABLE companies (
    name     TEXT PRIMARY KEY,
    domain   TEXT,
    ats_type TEXT,
    ats_slug TEXT,
    blocked  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE model_usage (
    id         INTEGER PRIMARY KEY,
    date       TEXT NOT NULL,      -- YYYY-MM-DD local
    ts         TEXT NOT NULL DEFAULT (datetime('now')),
    model      TEXT NOT NULL,
    task       TEXT NOT NULL,
    tokens_in  INTEGER NOT NULL,
    tokens_out INTEGER NOT NULL,
    est_cost   REAL NOT NULL DEFAULT 0
);
CREATE INDEX idx_usage_date ON model_usage(date);
