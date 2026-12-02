-- P4 reply tracking: emails in the bot inbox that match a posting already applied to, and what
-- they look like (rejected / interview / received / other). A row is only ever a *suggestion*:
-- nothing changes a posting's status until the human accepts it on the dashboard (which then
-- writes the same `reviews` row the status dropdown writes). Mail that matches no posting is
-- never stored. `message_id` is unique so re-running a sync is idempotent. `source` is how the
-- kind was decided: 'tier0' (regex phrase sets) or 'model' (router task classify_reply, with
-- the model id + prompt_version, so it is never re-run for the same pair). `other` rows are
-- stored already `ignored` - nothing to suggest, but a re-sync must not classify them again.
CREATE TABLE replies (
    id             INTEGER PRIMARY KEY,
    message_id     TEXT NOT NULL UNIQUE,
    posting_id     INTEGER NOT NULL REFERENCES postings(id),
    received_at    TEXT NOT NULL,          -- UTC 'YYYY-MM-DD HH:MM:SS' (IMAP INTERNALDATE)
    sender         TEXT NOT NULL,          -- 'Display Name <address>'
    subject        TEXT NOT NULL,
    snippet        TEXT NOT NULL,          -- first <= 200 chars of the plain text, URLs stripped
    kind           TEXT NOT NULL CHECK (kind IN ('rejected','interview','received','other')),
    source         TEXT NOT NULL CHECK (source IN ('tier0','model')),
    model          TEXT,
    prompt_version INTEGER,
    state          TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','accepted','ignored')),
    decided_at     TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_replies_posting ON replies(posting_id, state);

-- Single row: when the last sync that classified everything it saw started. The next sync
-- reads the inbox since then (a day of slack: IMAP SINCE is day-granular).
CREATE TABLE reply_sync (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    scanned_through TEXT NOT NULL
);
