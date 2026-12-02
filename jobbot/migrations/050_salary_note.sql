-- H-1B matching rework: the LCA fallback now says how it matched ("H-1B median $150k from 12
-- filings (same job family, all levels)"). Stored with the cached estimate so the dashboard
-- tooltip needn't re-run the match. NULL for levels.fyi rows and for rows cached before this.
ALTER TABLE salary_estimates ADD COLUMN note TEXT;
