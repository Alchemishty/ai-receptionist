-- Identity plan Task 4 (identity design §3.8): weak signals are stored apart from red flags.
-- `risk_flags` now holds red flags only; weak signals never affect a decision and are recorded
-- only (the review UI, Plan 3, will show them).

ALTER TABLE decisions ADD COLUMN weak_signals text[] NOT NULL DEFAULT '{}';
