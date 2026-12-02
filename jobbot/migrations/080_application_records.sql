-- Strict application records: what exactly was sent for every applied posting. A snapshot,
-- not a pointer - postings.description can change on rediscovery, so the JD text is copied.
-- resume_file points into data/resumes/, which is content-addressed (sha256 prefix in the
-- name), so an old resume is never overwritten by a newer one.
CREATE TABLE application_records (
    posting_id     INTEGER PRIMARY KEY REFERENCES postings(id),
    posting_url    TEXT,
    jd_text        TEXT,
    resume_file    TEXT,
    resume_version TEXT,
    resume_sha256  TEXT,
    cover_letter   TEXT,     -- the letter text itself, NULL when none was sent
    submitted_at   TEXT NOT NULL DEFAULT (datetime('now')),
    recorded_by    TEXT      -- "jobbot" | "you in the bot window" | "dashboard" | "cli"
);
