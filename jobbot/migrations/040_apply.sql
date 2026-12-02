-- P3a apply-with-bot. SQLite can't ALTER a CHECK, so rebuild `applications` with the new
-- statuses (filling, awaiting_final_confirm, confirmed, cancelled), the per-application email
-- the bot types on the form, `answers` (JSON: the free-text answers the bot drafted - question,
-- draft, final text the human approved/edited, and what was last written into the form - so
-- there's a record of what was submitted), and updated_at for the dashboard. Reason for
-- needs_human/failed stays in `error`.
CREATE TABLE applications_new (
    posting_id   INTEGER PRIMARY KEY REFERENCES postings(id),
    status       TEXT NOT NULL
        CHECK (status IN ('approved','filling','awaiting_final_confirm','confirmed','submitting',
                          'submitted','failed','needs_human','cancelled')),
    submitted_at TEXT,
    receipt_dir  TEXT,
    error        TEXT,
    email        TEXT,
    answers      TEXT,
    updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
INSERT INTO applications_new (posting_id, status, submitted_at, receipt_dir, error)
    SELECT posting_id, status, submitted_at, receipt_dir, error FROM applications;
DROP TABLE applications;
ALTER TABLE applications_new RENAME TO applications;
CREATE INDEX idx_applications_status ON applications(status);
