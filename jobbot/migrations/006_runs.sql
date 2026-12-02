-- S3: `jobbot run` (discover -> score -> digest) logs one row per invocation so /usage can
-- show real per-run funnel counts and stage timing, instead of just cumulative DB totals.
CREATE TABLE runs (
    id              INTEGER PRIMARY KEY,
    run_id          TEXT NOT NULL,
    started_at      TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at     TEXT,
    discovered      INTEGER NOT NULL DEFAULT 0,
    filtered        INTEGER NOT NULL DEFAULT 0,
    rejected        INTEGER NOT NULL DEFAULT 0,
    scored          INTEGER NOT NULL DEFAULT 0,
    queued          INTEGER NOT NULL DEFAULT 0,
    below_threshold INTEGER NOT NULL DEFAULT 0,
    new_today       INTEGER NOT NULL DEFAULT 0,
    discover_ms     INTEGER,
    score_ms        INTEGER,
    digest_ms       INTEGER,
    errors          TEXT   -- json list
);
CREATE INDEX idx_runs_started ON runs(started_at);
