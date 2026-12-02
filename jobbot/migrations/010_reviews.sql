-- S6 dashboard: hand-tracked review actions (star/dismiss/applied/status/note). Append-only
-- log, same pattern as `scores` (jobbot/db.py's MAX(rowid) idiom) - current state for a
-- posting is "whatever the latest relevant row says", so undo is just deleting the last row
-- rather than needing separate undo logic per action type. `profile` is redundant with "one
-- sqlite file per profile" but kept because the S6 phase spec names it explicitly.
CREATE TABLE reviews (
    id         INTEGER PRIMARY KEY,
    posting_id INTEGER NOT NULL REFERENCES postings(id),
    profile    TEXT NOT NULL,
    action     TEXT NOT NULL CHECK (action IN ('star','unstar','dismiss','applied','status','note')),
    value      TEXT,
    note       TEXT,
    at         TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_reviews_posting ON reviews(posting_id);
CREATE INDEX idx_reviews_profile_at ON reviews(profile, at);
