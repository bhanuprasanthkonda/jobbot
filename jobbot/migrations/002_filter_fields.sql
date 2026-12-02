-- P1 discovery/filter needs a place to record *why* a posting was rejected or skipped, and
-- the Tier-0 function/seniority buckets (the initial schema had no columns for either).
ALTER TABLE postings ADD COLUMN reason TEXT;
ALTER TABLE postings ADD COLUMN function TEXT;
ALTER TABLE postings ADD COLUMN seniority TEXT;
