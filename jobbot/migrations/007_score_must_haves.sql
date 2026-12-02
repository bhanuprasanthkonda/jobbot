-- S5 scorer v2: persist the per-must-have met/partial/missing breakdown the model now
-- returns (jobbot/score.py FIT_CAP_*), alongside reasons/gaps/red_flags, for audit.
ALTER TABLE scores ADD COLUMN must_haves TEXT;
