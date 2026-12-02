-- S3 digest: the "New today" table needs each posting's top gaps alongside its reasons.
-- ScoreResult already returns `gaps` (jobbot/score.py) but score.py never persisted it.
ALTER TABLE scores ADD COLUMN gaps TEXT;
